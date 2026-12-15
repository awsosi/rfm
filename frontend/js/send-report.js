/**
 * Checks before folders are sent (PUSH, folder replace) and their report:
 * per folder, then per file, with the image rule, severity and message.
 *
 * A check is { path, name, status, validation } where status is ok, info,
 * warn or block, and validation is what the server answered.
 */

import { preflightCatalog } from './api.js';
import { t } from './i18n.js';
import { showDialog } from './utils.js';

const SEVERITIES = ['block', 'warn', 'info'];

/**
 * The file name forms PIM accepts, as examples the user can copy.
 *
 * ``allowed_name_suffixes`` is configurable (Admin Panel -> Directory Content
 * Validation), so the message must be built from what the server sent rather
 * than hard-coding "3.png" in every locale.
 *
 * @param {Object} content - the content gate result from the 422 detail
 * @returns {string} e.g. "3.png, 3_ai.png"
 */
function acceptedNameForms(content) {
    const suffixes = Array.isArray(content?.allowed_name_suffixes)
        ? content.allowed_name_suffixes
        : [];
    return ['3.png', ...suffixes.map(suffix => `3${suffix}.png`)].join(', ');
}

/**
 * Turn a structured validation rejection into readable, localised text.
 *
 * The backend returns i18n keys (never English prose) plus the numbers and
 * names needed to fill them, so both gates render correctly in pl-PL and
 * en-US without the server knowing the user's locale.
 *
 * @param {Object} validation - { catalog, content } from the 422 detail
 * @returns {string} Multi-line message ready for the modal
 */
export function formatValidationFailure(validation) {
    const lines = [];
    const catalog = validation?.catalog || {};
    const content = validation?.content || {};

    if (catalog.valid === false) {
        lines.push(t('validation.catalogTitle'));
        if (catalog.reason) {
            lines.push(t(`validation.${catalog.reason}`, { name: catalog.catalog_name || '' }));
        }
        if (Array.isArray(catalog.suggestions) && catalog.suggestions.length > 0) {
            lines.push('');
            lines.push(t('validation.suggestionsHeader'));
            catalog.suggestions.forEach(name => lines.push(`  • ${name}`));
        } else if (catalog.reason === 'catalogValidation.noMatch') {
            lines.push(t('validation.noSuggestions'));
        }
    }

    if (content.valid === false && content.staged) {
        // New content for an UPDATE was rejected after staging; nothing changed
        if (lines.length > 0) lines.push('');
        lines.push(t('validation.contentTitle'));
        const names = [
            ...(content.missing || []),
            ...(content.invalid_files || []).map(f => f.name)
        ].join(', ');
        lines.push(t(`validation.${content.reason}`, { names }));
        return lines.join('\n');
    }

    if (content.valid === false) {
        if (lines.length > 0) lines.push('');
        lines.push(t('validation.contentTitle'));
        const badNames = content.invalid_names || [];
        const doubleDots = content.double_dot_names || [];
        const nameRule = 'contentValidation.invalidFileNames';
        const dotRule = 'contentValidation.doubleDotNames';
        const forms = acceptedNameForms(content);
        if (content.reason) {
            const names = content.reason === nameRule
                ? badNames.join(', ')
                : content.reason === dotRule
                    ? doubleDots.join(', ')
                    : (content.invalid_files || []).map(f => f.name).join(', ');
            lines.push(t(`validation.${content.reason}`, {
                images: content.image_count ?? 0,
                required: content.min_required ?? 0,
                names: names,
                forms: forms
            }));
        }
        if (content.reason !== dotRule && doubleDots.length > 0) {
            lines.push(t(`validation.${dotRule}`, { names: doubleDots.join(', ') }));
        }
        if (content.reason !== nameRule && badNames.length > 0) {
            // Reported alongside another failure, so the user can fix both at once
            lines.push(t(`validation.${nameRule}`, {
                names: badNames.join(', '),
                forms: forms
            }));
        }
        lines.push('');
        lines.push(t('validation.summary', {
            images: content.image_count ?? 0,
            required: content.min_required ?? 0,
            total: content.total_files ?? 0
        }));
        // A file already listed as a bad name will not be sent anywhere
        const garbage = (content.non_image_files || [])
            .filter(name => !badNames.includes(name) && !doubleDots.includes(name));
        if (garbage.length > 0) {
            lines.push(t('validation.garbageNote', {
                count: garbage.length,
                names: garbage.slice(0, 10).join(', ')
            }));
        }
    }

    return lines.join('\n');
}

/**
 * Present a validation rejection without image rules (UPDATE). Informational:
 * these gates are hard blocks with no override.
 *
 * @param {Object} validation - { catalog, content }
 */
export async function showValidationFailure(validation) {
    await showDialog({
        title: t('validation.title'),
        message: formatValidationFailure(validation),
        hideCancel: true,
        confirmLabel: t('modal.close')
    });
}

const folderName = path => path.replace(/[\\/]+$/, '').split(/[\\/]/).pop();

function toCheck(path, validation) {
    const failed = validation.catalog?.valid === false || validation.content?.valid === false;
    const status = failed ? 'block' : (validation.images?.status || 'ok');
    return { path, name: folderName(path), status, validation };
}

/** A check from the 422 detail of a refused operation. */
export function checkFromRefusal(path, detail) {
    return toCheck(path, detail);
}

/**
 * Check folders one after another, without sending anything.
 *
 * @param {string[]} paths - Path A folders
 * @param {number} workerId
 * @param {string} scope - 'push' or 'replace': which image rules apply
 * @param {Function} [onProgress] - called with (done, total) before each folder
 * @returns {Promise<Object[]>} checks, in the order of paths
 */
export async function checkFolders(paths, workerId, scope, onProgress = () => {}) {
    const checks = [];
    for (const path of paths) {
        onProgress(checks.length, paths.length);
        try {
            checks.push(toCheck(path, await preflightCatalog(path, workerId, scope)));
        } catch (error) {
            // Not checked means not sent
            checks.push({ path, name: folderName(path), status: 'block', validation: {}, error: error.message });
        }
    }
    return checks;
}

/** Run ids whose warnings the user saw and confirmed. */
export function acceptedWarnings(checks) {
    return checks.filter(check => check.status === 'warn').map(check => check.validation.images.run_id);
}

/** Files and subfolders that stay in the source folder. */
export function skippedCount(check) {
    const content = check.validation.content || {};
    return (content.skipped_files || []).length + (content.skipped_subfolders || 0);
}

export function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
}

/** The results of the image rules, grouped by file. */
export function buildRuleResults(results) {
    const list = element('ul', 'rule-results');
    const files = new Map();
    results.forEach(result => {
        const key = result.file || '';
        if (!files.has(key)) files.set(key, []);
        files.get(key).push(result);
    });
    [...files.entries()]
        .sort(([a], [b]) => a.localeCompare(b, undefined, { numeric: true }))
        .forEach(([file, found]) => {
            const item = element('li');
            if (file) item.appendChild(element('strong', null, file));
            const rules = element('ul');
            found.sort((a, b) => SEVERITIES.indexOf(a.severity) - SEVERITIES.indexOf(b.severity));
            found.forEach(result => {
                const line = element('li');
                line.append(
                    element('span', `severity severity-${result.severity}`, t(`sendReport.severity.${result.severity}`)),
                    element('span', 'rule-name', result.rule),
                    element('span', 'rule-message', result.message)
                );
                rules.appendChild(line);
            });
            item.appendChild(rules);
            list.appendChild(item);
        });
    return list;
}

/** Which files stay in the source folder, and why. Null when none do. */
export function buildSkippedList(files = [], subfolders = 0) {
    if (files.length === 0 && !subfolders) return null;
    const block = element('details', 'skipped-files');
    block.appendChild(element('summary', null, t('sendReport.skippedHeader', { count: files.length + subfolders })));
    const list = element('ul');
    files.forEach(file => list.appendChild(
        element('li', null, `${file.name} — ${t(`sendReport.skipped.${file.reason}`)}`)
    ));
    if (subfolders) list.appendChild(element('li', null, t('sendReport.skipped.subfolders', { count: subfolders })));
    block.appendChild(list);
    return block;
}

function buildFolder(check) {
    const { catalog = {}, content = {}, images } = check.validation;
    const block = element('section', `check-folder status-${check.status}`);
    const heading = element('h4');
    heading.append(
        element('span', `severity severity-${check.status}`, t(`sendReport.status.${check.status}`)),
        element('span', null, check.name)
    );
    heading.title = check.path;
    block.appendChild(heading);
    if (check.error) {
        block.appendChild(element('p', 'text-danger', t('sendReport.checkFailed', { error: check.error })));
    }
    if (catalog.valid === false || content.valid === false) {
        block.appendChild(element('p', 'check-text', formatValidationFailure(check.validation)));
    }
    if (images?.results?.length > 0) block.appendChild(buildRuleResults(images.results));
    const skipped = buildSkippedList(content.skipped_files, content.skipped_subfolders);
    if (skipped) block.appendChild(skipped);
    return block;
}

/**
 * Show the checks of folders, blocked ones first.
 *
 * @param {Object} options
 * @param {string} options.title
 * @param {Object[]} options.checks
 * @param {string|null} [options.confirmLabel] - Offers to go on; null: only closes.
 *     With warnings among the folders that can be sent, the button needs the
 *     "I accept the warnings" checkbox first.
 * @returns {Promise<boolean>} true when the user goes on
 */
export function showSendReport({ title, checks, confirmLabel = null }) {
    return new Promise(resolve => {
        const modal = element('div', 'modal');
        modal.id = 'send-report-modal';
        modal.setAttribute('role', 'dialog');
        modal.setAttribute('aria-modal', 'true');
        modal.setAttribute('aria-labelledby', 'send-report-title');
        const content = element('div', 'modal-content modal-wide');

        const header = element('div', 'modal-header');
        const heading = element('h3', null, title);
        heading.id = 'send-report-title';
        header.appendChild(heading);

        const body = element('div', 'modal-body');
        const count = status => checks.filter(check => check.status === status).length;
        const summary = [...SEVERITIES, 'ok'].filter(count)
            .map(status => `${t(`sendReport.status.${status}`)}: ${count(status)}`).join(' • ');
        body.appendChild(element('p', 'check-summary', summary));
        if (count('block') > 0 && confirmLabel) {
            body.appendChild(element('p', null, t('sendReport.blockedNotSent')));
        }
        const order = [...SEVERITIES, 'ok'];
        [...checks].sort((a, b) => order.indexOf(a.status) - order.indexOf(b.status))
            .forEach(check => body.appendChild(buildFolder(check)));

        const footer = element('div', 'modal-footer');
        const finish = approved => {
            modal.remove();
            resolve(approved);
        };
        const cancel = element('button', 'btn btn-secondary', t(confirmLabel ? 'modal.cancel' : 'modal.close'));
        cancel.type = 'button';
        cancel.addEventListener('click', () => finish(false));
        footer.appendChild(cancel);
        if (confirmLabel) {
            const go = element('button', 'btn btn-primary', confirmLabel);
            go.type = 'button';
            go.addEventListener('click', () => finish(true));
            if (count('warn') > 0) {
                const label = element('label', 'accept-warnings');
                const checkbox = element('input');
                checkbox.type = 'checkbox';
                checkbox.id = 'accept-warnings';
                go.disabled = true;
                checkbox.addEventListener('change', () => { go.disabled = !checkbox.checked; });
                label.append(checkbox, element('span', null, t('sendReport.acceptWarnings')));
                footer.prepend(label);
            }
            footer.appendChild(go);
        }
        content.append(header, body, footer);
        modal.appendChild(content);
        document.body.appendChild(modal);
        cancel.focus();
    });
}
