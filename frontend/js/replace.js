/**
 * "Podmiana zawartości folderu": swap a published catalog for the folder
 * selected in Path A.
 *
 * One folder at a time: check, preview (removed / added / overwritten),
 * explicit confirmation, replace. The server decides who may use it, checks
 * everything again and refuses when either folder changed after the preview.
 */

import { apiRequest } from './api.js';
import { t } from './i18n.js';
import { showError, showSuccess } from './ui.js';
import { buildRuleResults, buildSkippedList, checkFromRefusal, element, showSendReport } from './send-report.js';

/** Names grouped under a heading; long lists scroll. */
function buildNames(titleKey, names, className) {
    const block = element('div', `replace-names ${className}`);
    block.appendChild(element('h4', null, t(titleKey, { count: names.length })));
    const list = element('ul');
    names.forEach(name => list.appendChild(element('li', null, name)));
    block.appendChild(names.length > 0 ? list : element('p', 'text-muted', t('replace.none')));
    return block;
}

/**
 * Show the section when this user may replace folders.
 *
 * @param {Object} options
 * @param {Function} options.selection - () => entries selected in Path A
 * @param {Function} options.workerId - () => worker id
 * @param {Function} options.onReplaced - called after a replace
 * @returns {Promise<Function>} call it whenever the selection changed
 */
export async function setupReplaceSection({ selection, workerId, onReplaced }) {
    const section = document.getElementById('replace-section');
    try {
        if (!(await apiRequest('/api/operations/replace/access')).allowed) return () => {};
    } catch (error) {
        console.warn('Folder replace is not available:', error);
        return () => {};
    }
    section.hidden = false;

    const folder = document.getElementById('replace-folder');
    const checkButton = document.getElementById('replace-check');
    const output = document.getElementById('replace-output');
    let busy = false;

    const selected = () => {
        const entries = selection();
        return entries.length === 1 && entries[0].is_directory && entries[0].name !== '..' ? entries[0] : null;
    };
    const update = () => {
        const entry = selected();
        folder.textContent = entry ? entry.name : t('replace.selectOne');
        folder.classList.toggle('text-muted', !entry);
        checkButton.disabled = busy || !entry;
        // A preview belongs to the folder it was made for
        if (!busy && output.dataset.path && output.dataset.path !== entry?.path) clear();
    };
    const clear = () => {
        output.textContent = '';
        delete output.dataset.path;
    };
    // A message belongs to no preview, so a new selection keeps it
    const message = (text, className = '') => {
        clear();
        output.appendChild(element('p', className, text));
    };

    async function run(work) {
        busy = true;
        update();
        output.querySelectorAll('button, input').forEach(control => { control.disabled = true; });
        try {
            await work();
        } finally {
            busy = false;
            update();
        }
    }

    const send = (endpoint, path, body) => apiRequest(`/api/operations/replace${endpoint}`, {
        method: 'POST',
        body: JSON.stringify({ source_path: path, worker_id: workerId(), ...body })
    });

    /**
     * Send a request; on image warnings ask once and repeat with the consent.
     * @returns {Promise<{answer: Object, accepted: number[]}|null>} null when refused
     */
    async function sendChecked(endpoint, path, body, accepted = []) {
        try {
            return { answer: await send(endpoint, path, { ...body, accept_warnings: accepted }), accepted };
        } catch (error) {
            const detail = error.detail || {};
            if (detail.error === 'validation_failed') {
                const check = checkFromRefusal(path, detail);
                const approved = await showSendReport({
                    title: t(check.status === 'warn' ? 'replace.warningsTitle' : 'replace.blockedTitle'),
                    checks: [check],
                    confirmLabel: check.status === 'warn' ? t('replace.continue') : null
                });
                if (approved) return sendChecked(endpoint, path, body, [detail.images.run_id]);
                message(t(check.status === 'warn' ? 'replace.cancelled' : 'replace.blocked'), 'text-danger');
                return null;
            }
            clear();
            const block = element('div', 'text-danger');
            block.appendChild(element('p', null, detail.message || error.message));
            if ((detail.matches || []).length > 1) {
                const list = element('ul');
                detail.matches.forEach(match => list.appendChild(element('li', null, match)));
                block.appendChild(list);
            }
            output.appendChild(block);
            return null;
        }
    }

    function showPlan(path, plan, accepted) {
        output.textContent = '';
        output.dataset.path = path;
        output.appendChild(element('p', null, t('replace.target', { path: plan.catalog_path })));
        const lists = element('div', 'replace-lists');
        lists.append(
            buildNames('replace.removed', plan.removed, 'removed'),
            buildNames('replace.added', plan.added, 'added'),
            buildNames('replace.overwritten', plan.overwritten, 'overwritten')
        );
        output.appendChild(lists);
        if (plan.images.results.length > 0) output.appendChild(buildRuleResults(plan.images.results));
        const skipped = buildSkippedList(plan.skipped_files, plan.skipped_subfolders);
        if (skipped) output.appendChild(skipped);
        output.appendChild(element('p', null, plan.retention_days > 0
            ? t('replace.backup', { path: plan.backup_path, days: plan.retention_days })
            : t('replace.backupForever', { path: plan.backup_path })));

        const label = element('label', 'replace-confirm');
        const checkbox = element('input');
        checkbox.type = 'checkbox';
        checkbox.id = 'replace-confirm';
        label.append(checkbox, element('span', null, t('replace.confirm', { path: plan.catalog_path })));
        const dryRun = element('button', 'btn btn-secondary', t('replace.dryRun'));
        const go = element('button', 'btn btn-danger', t('replace.run'));
        dryRun.id = 'replace-dry-run';
        go.id = 'replace-run';
        dryRun.type = go.type = 'button';
        go.disabled = true;
        checkbox.addEventListener('change', () => { go.disabled = !checkbox.checked; });
        const request = { plan_token: plan.token };
        dryRun.addEventListener('click', () => run(async () => {
            const done = await sendChecked('', path, { ...request, dry_run: true }, accepted);
            if (!done) return;
            showPlan(path, done.answer.plan, done.accepted);
            output.prepend(element('p', 'text-success', t('replace.dryRunOk')));
        }));
        go.addEventListener('click', () => run(async () => {
            output.prepend(element('p', null, t('replace.running')));
            const done = await sendChecked('', path, request, accepted);
            if (done) {
                const operation = done.answer.operation;
                showSuccess(t('replace.done', { path: plan.catalog_path }));
                message(t('replace.doneDetails', {
                    id: operation.id, path: plan.catalog_path, backup: done.answer.plan.backup_path
                }), 'text-success');
                (operation.params_json?.warnings || []).forEach(warning =>
                    output.appendChild(element('p', 'text-danger', `⚠ ${warning}`)));
            } else {
                showError(t('replace.failed'));
            }
            await onReplaced();
        }));
        const actions = element('div', 'replace-actions');
        actions.append(label, dryRun, go);
        output.appendChild(actions);
    }

    checkButton.addEventListener('click', () => run(async () => {
        const { path } = selected();
        message(t('replace.checking'));
        const done = await sendChecked('/preview', path, {});
        if (done) showPlan(path, done.answer, done.accepted);
    }));
    return update;
}
