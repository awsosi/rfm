/**
 * Admin Panel tab "Reguły zdjęć": image rules, their history, a test on a
 * file, and the settings of only-photos mode and folder replace.
 *
 * Rules are edited as a draft. Nothing applies until "Zapisz zmiany", which
 * stores a new version; the server checks the whole draft and refuses it when
 * somebody saved meanwhile. Texts are Polish only, like the rule messages.
 */

import { apiRequest } from './api.js';
import { element } from './send-report.js';
import { formatDateTime, showConfirm, showNotification } from './utils.js';

const BASE = '/api/admin/image-rules';
const HISTORY_PAGE = 20;

const SEVERITIES = { block: 'Blokada', warn: 'Ostrzeżenie', info: 'Informacja' };
const SCOPES = { both: 'Wysyłanie i podmiana', push: 'Tylko wysyłanie', replace: 'Tylko podmiana' };
const ON_MISSING = { skip: 'Pomiń', warn: 'Ostrzeż', block: 'Zablokuj' };
// The same setting on the list row, where the badge only covers a wrong value
const ON_MISSING_RESULT = { skip: 'pominięcie', warn: 'ostrzeżenie', block: 'blokada' };
const FORMATS = { jpg: 'JPG', png: 'PNG', tif: 'TIFF', webp: 'WebP', gif: 'GIF', bmp: 'BMP' };
const STATES = { pass: 'Spełniona', fail: 'Niespełniona', missing: 'Brak tagu', skip: 'Pominięta' };
const OPERATORS = {
    '=': '= równe', '!=': '≠ różne', '<': '< mniejsze', '<=': '≤ mniejsze lub równe', '>': '> większe',
    '>=': '≥ większe lub równe', 'in': 'jest na liście', 'not in': 'nie ma na liście', 'regex': 'pasuje do wyrażenia',
    'exists': 'tag istnieje', 'not exists': 'tag nie istnieje'
};

// Form fields of each built-in rule's parameters: [key, type, label, choices or hint]
const PARAMS = {
    dimensions: [
        ['width', 'number', 'Szerokość (px)'],
        ['height', 'number', 'Wysokość (px)'],
        ['mode', 'select', 'Porównanie', { exact: 'Dokładnie', min: 'Co najmniej', max: 'Najwyżej' }],
        ['tolerance', 'number', 'Tolerancja (px)']
    ],
    dpi: [
        ['min', 'number', 'Minimum (dpi)'],
        ['max', 'number', 'Maksimum (dpi)'],
        ['precision', 'number', 'Miejsca po przecinku przy zaokrąglaniu'],
        ['source', 'select', 'Źródło wartości', {
            container: 'Kontener pliku (pHYs / JFIF / TIFF)', exif: 'EXIF', xmp: 'XMP',
            any: 'Dowolne z nich', all_must_match: 'Wszystkie muszą się zgadzać'
        }]
    ],
    color_mode: [
        ['allowed_types', 'checks', 'Dozwolone tryby', {
            rgb: 'RGB', gray: 'Skala szarości', palette: 'Paleta', cmyk: 'CMYK', lab: 'Lab'
        }],
        ['alpha_allowed', 'boolean', 'Kanał alfa dozwolony'],
        ['allowed_bit_depths', 'numberChecks', 'Dozwolone głębie (bit); brak zaznaczenia: dowolna', {
            1: '1', 2: '2', 4: '4', 8: '8', 16: '16', 32: '32'
        }]
    ],
    icc_profile: [
        ['descriptions', 'lines', 'Dozwolone nazwy profilu (po jednej w wierszu)'],
        ['match', 'select', 'Porównanie', { exact: 'Dokładnie', contains: 'Zawiera', regex: 'Wyrażenie regularne' }],
        ['require_rgb', 'boolean', 'Przestrzeń kolorów profilu musi być RGB']
    ],
    photoshop_mode: [
        ['allowed', 'numberChecks', 'Dozwolone tryby', {
            0: '0 bitmapa', 1: '1 skala szarości', 2: '2 indeksowany', 3: '3 RGB', 4: '4 CMYK',
            7: '7 wielokanałowy', 8: '8 bichromia', 9: '9 Lab'
        }]
    ],
    desaturation: [
        ['saturation_threshold', 'optional', 'Nasycenie (Saturation): błąd, gdy ≤'],
        ['check_grayscale', 'boolean', 'Błąd przy konwersji na skalę szarości (ConvertToGrayscale)'],
        ['vibrance_threshold', 'optional', 'Jaskrawość (Vibrance): błąd, gdy ≤'],
        ['hsl_threshold', 'optional', 'Nasycenie poszczególnych kolorów (HSL): błąd, gdy ≤'],
        ['hsl_mode', 'select', 'Nasycenie kolorów sprawdzaj', { all: 'Gdy dotyczy wszystkich kolorów', any: 'Gdy dotyczy dowolnego koloru' }]
    ],
    file_size: [
        ['min_kb', 'optional', 'Minimum (kB)'],
        ['max_kb', 'optional', 'Maksimum (kB)']
    ],
    format_consistency: []
};

const FIELD_LABELS = {
    enabled: 'włączona', name: 'nazwa', severity: 'skutek', scope: 'zakres', on_missing: 'brak tagu',
    message: 'komunikat', formats: 'formaty', exceptions: 'wyjątki', 'params.conditions': 'warunki'
};

const state = { version: 0, saved: '', rules: [], defaults: [], open: new Set(), historyShown: 0 };
const $ = id => document.getElementById(id);
const clone = value => JSON.parse(JSON.stringify(value));
const isDirty = () => JSON.stringify(state.rules) !== state.saved;

function errorText(error) {
    return (error.detail?.errors || [error.detail?.message || error.message]).join('\n');
}

// ---------------------------------------------------------------------------
// Form controls: each writes into ``target[key]`` and reports the change
// ---------------------------------------------------------------------------

let controlCount = 0;

function labelled(text, control, hint) {
    const group = element('div', 'form-group');
    const label = element('label', null, text);
    control.id = control.id || `rule-control-${++controlCount}`;
    label.htmlFor = control.id;
    group.append(label, control);
    if (hint) group.appendChild(element('small', null, hint));
    return group;
}

function input(target, key, type, changed) {
    const control = element(type === 'lines' ? 'textarea' : 'input', 'form-control');
    if (type === 'lines') {
        control.rows = 3;
        control.value = (target[key] || []).join('\n');
    } else {
        control.type = type === 'text' ? 'text' : 'number';
        if (control.type === 'number') control.step = 'any';
        control.value = target[key] ?? '';
    }
    control.addEventListener('input', () => {
        if (type === 'lines') target[key] = control.value.split('\n').map(v => v.trim()).filter(Boolean);
        else if (type === 'text') target[key] = control.value;
        else target[key] = control.value.trim() === '' ? null : Number(control.value);
        changed();
    });
    return control;
}

function select(target, key, choices, changed) {
    const control = element('select', 'form-control');
    Object.entries(choices).forEach(([value, label]) => {
        const option = element('option', null, label);
        option.value = value;
        control.appendChild(option);
    });
    control.value = target[key];
    control.addEventListener('change', () => {
        target[key] = control.value;
        changed();
    });
    return control;
}

function checkbox(text, checked, onChange) {
    const label = element('label', 'checkbox-label');
    const control = element('input');
    control.type = 'checkbox';
    control.checked = checked;
    control.addEventListener('change', () => onChange(control.checked));
    label.append(control, element('span', null, text));
    return label;
}

function checks(text, target, key, choices, changed, convert = v => v) {
    const group = element('fieldset', 'form-group rule-checks');
    group.appendChild(element('legend', null, text));
    Object.entries(choices).forEach(([raw, label]) => {
        const value = convert(raw);
        group.appendChild(checkbox(label, (target[key] || []).includes(value), on => {
            const others = (target[key] || []).filter(v => v !== value);
            target[key] = on ? [...others, value].sort() : others;
            changed();
        }));
    });
    return group;
}

function button(text, className, onClick) {
    const control = element('button', `btn btn-sm ${className}`, text);
    control.type = 'button';
    control.addEventListener('click', onClick);
    return control;
}

// ---------------------------------------------------------------------------
// Rules
// ---------------------------------------------------------------------------

function buildConditions(rule, changed) {
    const block = element('fieldset', 'form-group');
    block.appendChild(element('legend', null, 'Warunki problemu (muszą wystąpić wszystkie naraz)'));
    const conditions = rule.params.conditions;
    conditions.forEach((condition, index) => {
        const row = element('div', 'condition-row');
        const tag = input(condition, 'tag', 'text', changed);
        tag.setAttribute('list', 'image-tags');
        tag.placeholder = 'Grupa:Tag, np. XMP-crs:Saturation';
        tag.setAttribute('aria-label', 'Tag');
        const value = element('input', 'form-control');
        const noValue = () => ['exists', 'not exists'].includes(condition.op);
        value.value = Array.isArray(condition.value) ? condition.value.join(', ') : (condition.value ?? '');
        value.placeholder = 'Wartość (listę rozdziel przecinkami)';
        value.setAttribute('aria-label', 'Wartość');
        value.disabled = noValue();
        value.addEventListener('input', () => {
            condition.value = value.value;
            changed();
        });
        const operator = select(condition, 'op', OPERATORS, () => {
            value.disabled = noValue();
            changed();
        });
        operator.setAttribute('aria-label', 'Operator');
        row.append(tag, operator, value, button('Usuń warunek', 'btn-secondary', () => {
            conditions.splice(index, 1);
            renderRules();
        }));
        block.appendChild(row);
    });
    block.appendChild(button('Dodaj warunek', 'btn-secondary', () => {
        conditions.push({ tag: '', op: '=', value: '' });
        renderRules();
    }));
    return block;
}

function buildRuleForm(rule, changed) {
    const form = element('div', 'rule-form');
    form.append(
        labelled('Nazwa', input(rule, 'name', 'text', changed)),
        labelled('Skutek naruszenia', select(rule, 'severity', SEVERITIES, changed)),
        labelled('Zakres', select(rule, 'scope', SCOPES, changed)),
        labelled('Gdy w pliku brak potrzebnego tagu', select(rule, 'on_missing', ON_MISSING, changed))
    );
    if (rule.kind === 'custom') {
        form.appendChild(buildConditions(rule, changed));
    } else {
        PARAMS[rule.kind].forEach(([key, type, label, choices]) => {
            if (type === 'select') form.appendChild(labelled(label, select(rule.params, key, choices, changed)));
            else if (type === 'checks') form.appendChild(checks(label, rule.params, key, choices, changed));
            else if (type === 'numberChecks') form.appendChild(checks(label, rule.params, key, choices, changed, Number));
            else if (type === 'boolean') {
                form.appendChild(checkbox(label, Boolean(rule.params[key]), on => {
                    rule.params[key] = on;
                    changed();
                }));
            } else {
                form.appendChild(labelled(label, input(rule.params, key, type, changed),
                    type === 'optional' ? 'Puste pole wyłącza to sprawdzenie' : null));
            }
        });
    }
    const wide = group => {
        group.classList.add('rule-wide');
        return group;
    };
    form.append(
        wide(labelled('Komunikat', input(rule, 'message', 'text', changed),
            'Pola: {file} plik, {folder} folder, {rule} reguła, {value} wartość w pliku, {expected} wartość wymagana')),
        checks('Formaty plików (brak zaznaczenia: wszystkie)', rule, 'formats', FORMATS, changed),
        wide(labelled('Wyjątki: nazwy folderów, których reguła nie dotyczy', input(rule, 'exceptions', 'lines', changed),
            'Po jednym wzorcu w wierszu. * zastępuje dowolne znaki (SKARPETY*); re: rozpoczyna wyrażenie regularne (re:^PASEK \\d+)'))
    );
    const actions = element('div', 'rule-actions');
    if (rule.builtin) {
        actions.appendChild(button('Przywróć domyślne', 'btn-secondary', () => {
            state.rules[state.rules.indexOf(rule)] = clone(state.defaults.find(d => d.id === rule.id));
            renderRules();
        }));
    } else {
        actions.appendChild(button('Usuń regułę', 'btn-danger', async () => {
            if (!(await showConfirm(`Usunąć regułę „${rule.name}”? Zmiana zacznie działać po zapisaniu.`))) return;
            state.rules.splice(state.rules.indexOf(rule), 1);
            renderRules();
        }));
    }
    form.appendChild(actions);
    return form;
}

function updateSaveBar() {
    const dirty = isDirty();
    $('rules-save').disabled = !dirty;
    $('rules-discard').disabled = !dirty;
    $('rules-state').textContent = dirty
        ? 'Niezapisane zmiany. Jeszcze nie działają.' : `Obowiązuje wersja ${state.version}.`;
}

function renderRules() {
    const container = $('rules-list');
    container.textContent = '';
    state.rules.forEach(rule => {
        const card = element('details', 'rule-card');
        card.dataset.rule = rule.id;
        const summary = element('summary');
        const title = element('strong');
        const badge = element('span');
        const status = element('span', 'text-muted');
        const refresh = () => {
            title.textContent = rule.name || '(bez nazwy)';
            badge.className = `severity severity-${rule.severity}`;
            badge.textContent = SEVERITIES[rule.severity];
            status.textContent = [`brak tagu: ${ON_MISSING_RESULT[rule.on_missing]}`,
                rule.builtin ? 'wbudowana' : 'własna', SCOPES[rule.scope].toLowerCase()]
                .concat(rule.exceptions.length > 0 ? `wyjątki: ${rule.exceptions.length}` : []).join(' • ');
            card.classList.toggle('rule-disabled', !rule.enabled);
            updateSaveBar();
        };
        const enabled = checkbox('Włączona', rule.enabled, on => {
            rule.enabled = on;
            refresh();
        });
        // The switch sits in the summary but must not open the card
        enabled.addEventListener('click', event => event.stopPropagation());
        summary.append(enabled, title, badge, status);
        card.append(summary, buildRuleForm(rule, refresh));
        card.open = state.open.has(rule.id);
        card.addEventListener('toggle', () => state.open[card.open ? 'add' : 'delete'](rule.id));
        container.appendChild(card);
        refresh();
    });
    updateSaveBar();
}

function useRules({ version, config }) {
    state.version = version;
    state.rules = clone(config.rules);
    state.saved = JSON.stringify(state.rules);
    $('rules-comment').value = '';
    renderRules();
}

async function saveRules() {
    $('rules-errors').textContent = '';
    try {
        useRules(await apiRequest(BASE, {
            method: 'PUT',
            body: JSON.stringify({
                config: { rules: state.rules }, base_version: state.version, comment: $('rules-comment').value.trim() || null
            })
        }));
        showNotification('Zapisano reguły zdjęć', 'success');
        await loadHistory(true);
    } catch (error) {
        $('rules-errors').textContent = errorText(error);
        $('rules-errors').scrollIntoView({ block: 'center' });
    }
}

// ---------------------------------------------------------------------------
// Test on a file
// ---------------------------------------------------------------------------

async function testFile() {
    const output = $('rules-test-output');
    const file = $('rules-test-file').files[0];
    if (!file) {
        output.textContent = 'Wybierz plik.';
        return;
    }
    const form = new FormData();
    form.append('file', file, file.name);
    form.append('folder', $('rules-test-folder').value);
    form.append('config', JSON.stringify({ rules: state.rules }));
    output.textContent = 'Sprawdzanie…';
    $('rules-test-run').disabled = true;
    try {
        const answer = await apiRequest(`${BASE}/test-file`, { method: 'POST', body: form });
        output.textContent = '';
        output.append(
            table(['Reguła', 'Wynik', 'Skutek', 'Wyjaśnienie'], answer.results.map(r => [
                r.rule,
                element('span', `severity severity-${r.state === 'pass' ? 'pass' : (r.severity || 'none')}`, STATES[r.state]),
                r.severity ? SEVERITIES[r.severity] : '–',
                r.message || [r.value, r.expected && `wymagane: ${r.expected}`].filter(Boolean).join(', ')
            ]))
        );
        output.appendChild(element('h4', null, `Wszystkie tagi (${answer.tags.length})`));
        const filter = element('input', 'form-control');
        filter.placeholder = 'Filtruj tagi';
        filter.setAttribute('aria-label', 'Filtruj tagi');
        const tags = table(['Tag', 'Wartość'], answer.tags.map(({ tag, value }) => [
            element('code', null, tag), typeof value === 'object' ? JSON.stringify(value) : String(value).slice(0, 500)
        ]));
        filter.addEventListener('input', () => {
            const wanted = filter.value.trim().toLowerCase();
            tags.querySelectorAll('tbody tr').forEach(row => {
                row.hidden = !row.textContent.toLowerCase().includes(wanted);
            });
        });
        const scroll = element('div', 'tags-scroll');
        scroll.appendChild(tags);
        output.append(filter, scroll);
        await loadTags();
    } catch (error) {
        output.textContent = errorText(error);
    } finally {
        $('rules-test-run').disabled = false;
    }
}

function table(headers, rows) {
    const node = element('table', 'data-table');
    const head = element('tr');
    headers.forEach(text => head.appendChild(element('th', null, text)));
    const thead = element('thead');
    thead.appendChild(head);
    const body = element('tbody');
    rows.forEach(cells => {
        const row = element('tr');
        cells.forEach(cell => {
            const td = element('td');
            td.append(cell ?? '');
            row.appendChild(td);
        });
        body.appendChild(row);
    });
    node.append(thead, body);
    return node;
}

async function loadTags() {
    const tags = await apiRequest(`${BASE}/tags?limit=2000`);
    const list = $('image-tags');
    list.textContent = '';
    tags.forEach(({ tag, example }) => {
        const option = element('option', null, example ? `np. ${example.slice(0, 60)}` : '');
        option.value = tag;
        list.appendChild(option);
    });
}

// ---------------------------------------------------------------------------
// History
// ---------------------------------------------------------------------------

function describeChange(change) {
    if (change.change === 'added') return `Dodano regułę „${change.rule}”`;
    if (change.change === 'removed') return `Usunięto regułę „${change.rule}”`;
    const param = change.field.replace(/^params\./, '');
    const label = FIELD_LABELS[change.field]
        || Object.values(PARAMS).flat().find(([key]) => key === param)?.[2] || change.field;
    const show = value => {
        if (value === null || value === undefined || value === '') return 'brak';
        if (typeof value === 'boolean') return value ? 'tak' : 'nie';
        return typeof value === 'object' ? JSON.stringify(value) : String(value);
    };
    return `${change.rule}: ${label}: ${show(change.old)} → ${show(change.new)}`;
}

async function loadHistory(restart = false) {
    const body = $('rules-history');
    if (restart) {
        state.historyShown = 0;
        body.textContent = '';
    }
    const page = await apiRequest(`${BASE}/history?offset=${state.historyShown}&limit=${HISTORY_PAGE}`);
    page.items.forEach(item => {
        const row = element('tr');
        const changes = element('td');
        if (item.comment) changes.appendChild(element('p', null, item.comment));
        const list = element('ul');
        item.diff.forEach(change => list.appendChild(element('li', null, describeChange(change))));
        changes.appendChild(list);
        const action = element('td');
        if (item.version === state.version) {
            action.textContent = 'obowiązuje';
        } else {
            action.appendChild(button('Przywróć', 'btn-secondary', () => restore(item.version)));
        }
        row.append(
            element('td', null, String(item.version)), element('td', null, formatDateTime(item.created_at)),
            element('td', null, item.username || 'system'), changes, action
        );
        body.appendChild(row);
    });
    state.historyShown += page.items.length;
    $('rules-history-more').hidden = state.historyShown >= page.total;
}

async function restore(version) {
    const warning = isDirty() ? ' Niezapisane zmiany przepadną.' : '';
    if (!(await showConfirm(`Przywrócić wersję ${version}? Zacznie działać od razu.${warning}`))) return;
    try {
        useRules(await apiRequest(`${BASE}/restore/${version}`, {
            method: 'POST', body: JSON.stringify({ base_version: state.version })
        }));
        showNotification(`Przywrócono wersję ${version}`, 'success');
        await loadHistory(true);
    } catch (error) {
        showNotification(errorText(error), 'error');
    }
}

// ---------------------------------------------------------------------------
// Settings: only photos, folder replace
// ---------------------------------------------------------------------------

let settings = null;

function renderAccounts(accounts) {
    const body = $('replace-accounts');
    body.textContent = '';
    accounts.forEach(({ username, role }) => {
        const key = username.toLowerCase();
        const row = element('tr');
        const choice = { value: settings.replace_account_overrides[key] || '' };
        const control = select(choice, 'value', { '': 'Jak rola', allow: 'Zezwól', deny: 'Zabroń' }, () => {
            if (choice.value) settings.replace_account_overrides[key] = choice.value;
            else delete settings.replace_account_overrides[key];
        });
        control.setAttribute('aria-label', `Podmiana dla konta ${username}`);
        const cell = element('td');
        cell.appendChild(control);
        row.append(element('td', null, username), element('td', null, role), cell);
        body.appendChild(row);
    });
}

async function loadSettings() {
    const answer = await apiRequest(`${BASE}/settings`);
    settings = answer.settings;
    document.querySelectorAll('#photo-settings [data-setting]').forEach(control => {
        const value = settings[control.dataset.setting];
        if (control.dataset.role) control.checked = value.includes(control.dataset.role);
        else if (control.type === 'checkbox') control.checked = value;
        else control.value = value;
    });
    renderAccounts(answer.accounts);
}

async function saveSettings() {
    const roles = [];
    document.querySelectorAll('#photo-settings [data-setting]').forEach(control => {
        if (control.dataset.role) {
            if (control.checked) roles.push(control.dataset.role);
        } else if (control.type === 'checkbox') {
            settings[control.dataset.setting] = control.checked;
        } else {
            settings[control.dataset.setting] = control.type === 'number' ? Number(control.value) : control.value.trim();
        }
    });
    settings.replace_allowed_roles = roles;
    try {
        await apiRequest(`${BASE}/settings`, { method: 'PUT', body: JSON.stringify(settings) });
        showNotification('Zapisano ustawienia', 'success');
        await loadSettings();
    } catch (error) {
        showNotification(errorText(error), 'error', 8000);
    }
}

// ---------------------------------------------------------------------------

export function setupImageRules() {
    $('rules-save').addEventListener('click', saveRules);
    $('rules-discard').addEventListener('click', () => {
        state.rules = JSON.parse(state.saved);
        $('rules-errors').textContent = '';
        renderRules();
    });
    $('rules-defaults').addEventListener('click', async () => {
        if (!(await showConfirm('Przywrócić domyślne wartości wszystkich wbudowanych reguł? Własne reguły zostaną. Zmiana zacznie działać po zapisaniu.'))) return;
        state.rules = state.rules.map(rule => clone(state.defaults.find(d => d.id === rule.id) || rule));
        renderRules();
    });
    $('rules-add').addEventListener('click', () => {
        const id = `wlasna-${Date.now().toString(36)}`;
        state.rules.push({
            id, kind: 'custom', builtin: false, name: 'Nowa reguła', enabled: true, severity: 'warn', formats: [],
            scope: 'both', on_missing: 'skip', message: '{file}: {value}', exceptions: [],
            params: { conditions: [{ tag: '', op: '=', value: '' }] }
        });
        state.open.add(id);
        renderRules();
        $('rules-list').lastElementChild.scrollIntoView({ block: 'center' });
    });
    $('rules-test-run').addEventListener('click', testFile);
    $('rules-history-more').addEventListener('click', () => loadHistory());
    $('photo-settings-save').addEventListener('click', saveSettings);
    window.addEventListener('beforeunload', event => {
        if (isDirty()) event.preventDefault();
    });
}

/** Called whenever the tab opens; an unsaved draft is kept. */
export async function loadImageRules() {
    if (state.defaults.length > 0 && isDirty()) return;
    try {
        const answer = await apiRequest(BASE);
        state.defaults = answer.defaults;
        useRules(answer);
        await Promise.all([loadSettings(), loadTags(), loadHistory(true)]);
    } catch (error) {
        showNotification(`Nie udało się wczytać reguł: ${errorText(error)}`, 'error');
    }
}
