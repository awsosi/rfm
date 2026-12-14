/**
 * UI Module
 * Handles DOM updates and UI interactions
 */

import { formatFileSize, formatDate, formatDateTime, escapeHtml, showConfirm, showPrompt, showToast } from './utils.js';
import { t } from './i18n.js';

/**
 * Render file list in pane
 * @param {string} paneId - Pane ID ('a' or 'b')
 * @param {Array} files - Array of file objects
 * @param {boolean} append - Append to existing list
 */
export function renderFileList(paneId, files, append = false) {
    const tbody = document.getElementById(`file-list-body-${paneId}`);
    const noFiles = document.getElementById(`no-files-${paneId}`);
    const loading = document.getElementById(`loading-${paneId}`);

    // Hide loading indicator
    loading.classList.add('hidden');

    // Save selected paths before clearing to restore selection after refresh (multi selection)
    const selectedPaths = new Set();
    if (!append) {
        const selectedInputs = document.querySelectorAll(`#file-list-body-${paneId} .file-select:checked`);
        selectedInputs.forEach(input => {
            if (input.dataset.path) {
                selectedPaths.add(input.dataset.path);
            }
        });
        tbody.innerHTML = '';
    }

    // Ensure files is an array
    if (!Array.isArray(files)) {
        files = [];
    }

    if (files.length === 0 && !append) {
        noFiles.classList.remove('hidden');
        return;
    }

    noFiles.classList.add('hidden');

    files.forEach(file => {
        const row = createFileRow(file, paneId);
        tbody.appendChild(row);
    });

    // Restore selection after rendering (multi selection)
    if (selectedPaths.size > 0) {
        const inputs = tbody.querySelectorAll('.file-select');
        for (const input of inputs) {
            if (selectedPaths.has(input.dataset.path)) {
                input.checked = true;
                const row = input.closest('tr');
                if (row) {
                    row.classList.add('selected');
                }
                input.dispatchEvent(new Event('change', { bubbles: true }));
            }
        }
    }

    // Update load more button visibility
    const loadMoreBtn = document.getElementById(`load-more-${paneId}`);
    if (files.length >= 50) {
        loadMoreBtn.classList.remove('hidden');
    } else if (!append) {
        loadMoreBtn.classList.add('hidden');
    }
}

/**
 * Create file row element
 * @param {Object} file - File object
 * @param {string} paneId - Pane ID
 * @returns {HTMLElement} Table row element
 */
function createFileRow(file, paneId) {
    const row = document.createElement('tr');
    row.dataset.path = file.path;
    row.dataset.isDirectory = file.is_directory;
    row.dataset.isParentDir = file.is_parent_dir || false;
    row.dataset.sizeBytes = file.size_bytes || 0;
    row.dataset.modified = file.modified_at || '';
    row.dataset.name = file.name || '';

    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.className = 'file-select';
    checkbox.dataset.path = file.path;
    checkbox.dataset.isDirectory = file.is_directory;

    // Disable radio for parent directory (..)
    if (file.is_parent_dir) {
        checkbox.disabled = true;
        checkbox.style.visibility = 'hidden';
    }

    const radioCell = document.createElement('td');
    radioCell.appendChild(checkbox);

    const nameCell = document.createElement('td');
    const icon = document.createElement('span');
    icon.className = `file-icon ${file.is_directory ? 'folder' : 'file'}`;

    const nameSpan = document.createElement('span');
    nameSpan.className = `file-name ${file.is_directory ? 'folder' : ''}`;
    nameSpan.textContent = file.name;

    nameCell.appendChild(icon);
    nameCell.appendChild(nameSpan);

    const sizeCell = document.createElement('td');
    // Show human-readable size for files, '-' for directories
    if (file.is_directory || file.is_parent_dir) {
        sizeCell.textContent = '-';
    } else {
        sizeCell.textContent = formatFileSize(file.size_bytes || file.size || 0);
    }

    const modifiedCell = document.createElement('td');
    modifiedCell.textContent = file.modified_at ? formatDate(file.modified_at) : '-';

    row.appendChild(radioCell);
    row.appendChild(nameCell);
    row.appendChild(sizeCell);
    row.appendChild(modifiedCell);

    // Make directories clickable (single click on name cell to navigate)
    if (file.is_directory) {
        row.style.cursor = 'pointer';
        nameCell.style.cursor = 'pointer';

        // Single click on name cell to navigate
        nameCell.addEventListener('click', (e) => {
            // Don't navigate if clicking radio
            if (e.target.type !== 'radio') {
                navigateToDirectory(paneId, file.path);
            }
        });
    }

    // Add context menu handler
    row.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        showContextMenu(e.clientX, e.clientY, file, paneId);
    });

    // Add row selection (only for non-directory rows or when not clicking on name)
    row.addEventListener('click', (e) => {
        // Don't toggle checkbox if:
        // 1. Already clicking radio
        // 2. Clicking on name cell of a directory (navigation)
        // 3. Row is parent directory
        if (file.is_parent_dir) {
            return;
        }

        if (e.target.type !== 'checkbox' && !e.target.closest('td:nth-child(2)')) {
            checkbox.checked = !checkbox.checked;
            checkbox.dispatchEvent(new Event('change', { bubbles: true }));
        }
    });

    // Also handle checkbox change events
    checkbox.addEventListener('change', () => {
        if (checkbox.checked) {
            row.classList.add('selected');
        } else {
            row.classList.remove('selected');
        }
    });

    return row;
}

/**
 * Navigate to directory
 * @param {string} paneId - Pane ID
 * @param {string} path - Directory path
 */
export function navigateToDirectory(paneId, path) {
    const pathInput = document.getElementById(`path-input-${paneId}`);
    pathInput.value = path;

    // Trigger path change event
    const event = new CustomEvent('pathchange', { detail: { paneId, path } });
    document.dispatchEvent(event);
}

/**
 * Show loading indicator
 * @param {string} paneId - Pane ID
 */
export function showLoading(paneId) {
    const loading = document.getElementById(`loading-${paneId}`);
    const noFiles = document.getElementById(`no-files-${paneId}`);

    loading.classList.remove('hidden');
    noFiles.classList.add('hidden');
}

/**
 * Hide loading indicator
 * @param {string} paneId - Pane ID
 */
export function hideLoading(paneId) {
    const loading = document.getElementById(`loading-${paneId}`);
    loading.classList.add('hidden');
}

/**
 * Get selected file in pane (single selection with radio button)
 * @param {string} paneId - Pane ID
 * @returns {Array<Object>} Array with single selected file object, or empty array
 */
export function getSelectedFiles(paneId) {
    const selectedInputs = document.querySelectorAll(`#file-list-body-${paneId} .file-select:checked`);
    if (!selectedInputs.length) {
        return [];
    }

    return Array.from(selectedInputs).map(input => {
        const row = input.closest('tr');
        return {
            path: input.dataset.path,
            name: row.dataset.name,
            is_directory: row.dataset.isDirectory === 'true',
            size_bytes: parseInt(row.dataset.sizeBytes) || 0
        };
    });
}

/**
 * Clear selection in pane
 * @param {string} paneId - Pane ID
 */
export function clearSelection(paneId) {
    const inputs = document.querySelectorAll(`#file-list-body-${paneId} .file-select`);
    inputs.forEach(input => {
        input.checked = false;
        input.closest('tr').classList.remove('selected');
    });
}

/**
 * Show context menu
 * @param {number} x - X position
 * @param {number} y - Y position
 * @param {Object} file - File object
 * @param {string} paneId - Pane ID
 */
function showContextMenu(x, y, file, paneId) {
    const contextMenu = document.getElementById('context-menu');

    // Position menu
    contextMenu.style.left = `${x}px`;
    contextMenu.style.top = `${y}px`;
    contextMenu.classList.remove('hidden');

    // Remove existing event listeners
    const newMenu = contextMenu.cloneNode(true);
    contextMenu.parentNode.replaceChild(newMenu, contextMenu);

    // Add event listeners
    const menuItems = newMenu.querySelectorAll('li[data-action]');
    menuItems.forEach(item => {
        item.addEventListener('click', () => {
            handleContextMenuAction(item.dataset.action, file, paneId);
            hideContextMenu();
        });
    });

    // Hide menu on outside click
    setTimeout(() => {
        document.addEventListener('click', hideContextMenu, { once: true });
    }, 0);
}

/**
 * Hide context menu
 */
function hideContextMenu() {
    const contextMenu = document.getElementById('context-menu');
    contextMenu.classList.add('hidden');
}

/**
 * Handle context menu action
 * @param {string} action - Action name
 * @param {Object} file - File object
 * @param {string} paneId - Pane ID
 */
function handleContextMenuAction(action, file, paneId) {
    const event = new CustomEvent('contextmenuaction', {
        detail: { action, file, paneId }
    });
    document.dispatchEvent(event);
}

/**
 * Update operation status display
 * @param {string} message - Status message
 * @param {string} type - Message type (success, error, info)
 */
export function updateOperationStatus(message, type = 'info') {
    const statusMessage = document.getElementById('status-message');
    if (statusMessage) {
        statusMessage.textContent = message;
        statusMessage.className = `status-message status-${type}`;
    }
}

/**
 * Clear operation status
 */
export function clearOperationStatus() {
    const statusMessage = document.getElementById('status-message');
    if (statusMessage) {
        statusMessage.textContent = '';
        statusMessage.className = 'status-message';
    }
}

/**
 * Update progress bar
 * @param {number} percent - Progress percentage (0-100)
 */
export function updateProgress(percent) {
    const progressContainer = document.getElementById('progress-container');
    const progressFill = document.getElementById('progress-fill');
    const progressText = document.getElementById('progress-text');

    progressContainer.classList.remove('hidden');
    progressFill.style.width = `${percent}%`;
    progressText.textContent = `${Math.round(percent)}%`;
}

/**
 * Hide progress bar
 */
export function hideProgress() {
    const progressContainer = document.getElementById('progress-container');
    progressContainer.classList.add('hidden');
}

/**
 * Add operation to queue display
 * @param {Object} operation - Operation object
 */
export function addOperationToQueue(operation) {
    const queueList = document.getElementById('queue-list');
    const emptyMessage = queueList.querySelector('.queue-empty');

    if (emptyMessage) {
        emptyMessage.remove();
    }

    const queueItem = createQueueItem(operation);
    queueList.appendChild(queueItem);
}

/**
 * Update operation in queue
 * @param {Object} operation - Updated operation object
 */
export function updateOperationInQueue(operation) {
    const queueItem = document.querySelector(`[data-operation-id="${operation.operation_id}"]`);
    if (queueItem) {
        const newItem = createQueueItem(operation);
        queueItem.replaceWith(newItem);
    }
}

/**
 * Remove operation from queue
 * @param {string} operationId - Operation ID
 */
export function removeOperationFromQueue(operationId) {
    const queueItem = document.querySelector(`[data-operation-id="${operationId}"]`);
    if (queueItem) {
        queueItem.remove();
    }

    // Show empty message if no operations
    const queueList = document.getElementById('queue-list');
    if (queueList.children.length === 0) {
        const emptyMessage = document.createElement('p');
        emptyMessage.className = 'queue-empty';
        emptyMessage.textContent = 'No operations in queue';
        queueList.appendChild(emptyMessage);
    }
}

/**
 * Create queue item element
 * @param {Object} operation - Operation object
 * @returns {HTMLElement} Queue item element
 */
function createQueueItem(operation) {
    const item = document.createElement('div');
    item.className = 'queue-item';
    item.dataset.operationId = operation.operation_id;

    const info = document.createElement('div');
    info.className = 'queue-item-info';

    const title = document.createElement('div');
    title.className = 'queue-item-title';
    title.textContent = `${operation.operation_type}: ${operation.source_count || 0} file(s)`;

    const details = document.createElement('div');
    details.className = 'queue-item-details';
    details.textContent = `Status: ${operation.status}`;

    info.appendChild(title);
    info.appendChild(details);

    const status = document.createElement('div');
    status.className = 'queue-item-status';

    const statusBadge = document.createElement('span');
    statusBadge.className = `status-badge status-${operation.status}`;
    statusBadge.textContent = operation.status;

    status.appendChild(statusBadge);

    if (operation.status === 'in_progress') {
        const cancelBtn = document.createElement('button');
        cancelBtn.className = 'btn btn-sm btn-danger';
        cancelBtn.textContent = 'Cancel';
        cancelBtn.addEventListener('click', () => {
            const event = new CustomEvent('canceloperation', {
                detail: { operationId: operation.operation_id }
            });
            document.dispatchEvent(event);
        });
        status.appendChild(cancelBtn);
    }

    item.appendChild(info);
    item.appendChild(status);

    return item;
}

/**
 * "Select all" checkbox above a pane. It covers the folders currently listed
 * (after a search: the folders found), never files or "..".
 * @param {string} paneId - Pane ID
 * @param {Function} [onChange] - called after it changed the selection
 */
export function setupSelectAll(paneId, onChange) {
    const selectAll = document.getElementById(`select-all-${paneId}`);
    if (!selectAll) return;

    selectAll.addEventListener('change', () => {
        // Files are cleared too: one selected file would disable Push
        document.querySelectorAll(`#file-list-body-${paneId} .file-select`).forEach(input => {
            input.checked = selectAll.checked && !input.disabled && input.dataset.isDirectory === 'true';
            input.closest('tr').classList.toggle('selected', input.checked);
        });
        syncSelectAll(paneId);
        if (onChange) onChange();
    });
}

/**
 * Bring the "select all" checkbox and the counter in line with the rows.
 * @param {string} paneId - Pane ID
 * @param {boolean} [filtered] - the list shows search results
 */
export function syncSelectAll(paneId, filtered = false) {
    const selectAll = document.getElementById(`select-all-${paneId}`);
    const counter = document.getElementById(`selected-count-${paneId}`);
    if (!selectAll || !counter) return;

    const folders = Array.from(
        document.querySelectorAll(`#file-list-body-${paneId} .file-select[data-is-directory="true"]:not(:disabled)`)
    );
    const selected = folders.filter(input => input.checked).length;
    selectAll.disabled = folders.length === 0;
    selectAll.checked = folders.length > 0 && selected === folders.length;
    selectAll.indeterminate = selected > 0 && selected < folders.length;
    counter.textContent = t(filtered ? 'explorer.selectedCountFiltered' : 'explorer.selectedCount',
        { count: selected, total: folders.length });
}

/**
 * Show error message
 * @param {string} message - Error message
 */
export function showError(message) {
    showToast(message, 'error', 5000);
    updateOperationStatus(message, 'error');
}

/**
 * Show success message
 * @param {string} message - Success message
 */
export function showSuccess(message) {
    showToast(message, 'success', 3000);
    updateOperationStatus(message, 'success');
}

/**
 * Show info message
 * @param {string} message - Info message
 */
export function showInfo(message) {
    showToast(message, 'info', 3000);
    updateOperationStatus(message, 'info');
}

/**
 * Confirm action with user
 * @param {string} message - Confirmation message
 * @returns {Promise<boolean>}
 */
export async function confirmAction(message) {
    return await showConfirm(message);
}

/**
 * Prompt user for input
 * @param {string} message - Prompt message
 * @param {string} defaultValue - Default value
 * @returns {Promise<string|boolean>}
 */
export async function promptUser(message, defaultValue = '') {
    return await showPrompt(message, defaultValue);
}

/**
 * Disable operation buttons
 */
export function disableOperationButtons() {
    const buttons = document.querySelectorAll('.operations-buttons .btn');
    buttons.forEach(btn => btn.disabled = true);
}

/**
 * Enable operation buttons
 */
export function enableOperationButtons() {
    const buttons = document.querySelectorAll('.operations-buttons .btn');
    buttons.forEach(btn => btn.disabled = false);
}

/**
 * Get current path from pane
 * @param {string} paneId - Pane ID
 * @returns {string} Current path
 */
export function getCurrentPath(paneId) {
    const pathInput = document.getElementById(`path-input-${paneId}`);
    const defaultPath = paneId === 'a' ? 'A:' : 'B:';
    return pathInput.value || defaultPath;
}

/**
 * Set current path in pane
 * @param {string} paneId - Pane ID
 * @param {string} path - Path to set
 */
export function setCurrentPath(paneId, path) {
    const pathInput = document.getElementById(`path-input-${paneId}`);
    pathInput.value = path;
}

/* ==========================================
   VF REDESIGN - Operation Queue Table Rendering
   ========================================== */

/**
 * Render operation history in queue table (VF REDESIGN)
 */
export function renderOperationQueue(operations, append = false) {
    const tbody = document.getElementById('queue-table-body');
    const loadingIndicator = document.getElementById('loading-queue');
    const noOperationsMsg = document.getElementById('no-operations');

    if (!tbody) return;

    if (loadingIndicator) {
        loadingIndicator.classList.add('hidden');
    }

    // Save currently selected operation ID before clearing
    let selectedOperationId = null;
    if (!append) {
        selectedOperationId = getSelectedOperationId();
        tbody.innerHTML = '';
    }

    // Ensure operations is an array
    if (!Array.isArray(operations)) {
        operations = [];
    }

    if (operations.length === 0 && !append) {
        if (noOperationsMsg) {
            noOperationsMsg.classList.remove('hidden');
        }
        return;
    }

    if (noOperationsMsg) {
        noOperationsMsg.classList.add('hidden');
    }

    operations.forEach(operation => {
        const row = createOperationTableRow(operation);
        tbody.appendChild(row);
    });

    // Restore previously selected operation if it still exists
    if (selectedOperationId) {
        const checkbox = tbody.querySelector(`input[type="radio"][value="${selectedOperationId}"]`);
        if (checkbox && !checkbox.disabled) {
            checkbox.checked = true;
            const row = checkbox.closest('tr');
            if (row) {
                row.classList.add('selected');
            }
        }
    }
}

function createOperationTableRow(operation) {
    const row = document.createElement('tr');
    row.dataset.operationId = operation.id;
    row.dataset.operationType = operation.type;

    if (operation.selected) {
        row.classList.add('selected');
    }

    const checkboxCell = document.createElement('td');
    checkboxCell.className = 'col-select';
    const checkbox = document.createElement('input');
    checkbox.type = 'radio';
    checkbox.name = 'selected-operation';
    checkbox.value = operation.id;
    checkbox.dataset.operationType = operation.type;

    if (operation.type === 'PUSH' && operation.status === 'COMPLETED' && !operation.has_been_pulled) {
        checkbox.addEventListener('change', (e) => {
            document.querySelectorAll('#queue-table-body tr').forEach(r => {
                r.classList.remove('selected');
            });
            if (e.target.checked) {
                row.classList.add('selected');
            }
        });
    } else {
        checkbox.disabled = true;
        checkbox.style.visibility = 'hidden';
    }

    checkboxCell.appendChild(checkbox);
    row.appendChild(checkboxCell);

    const idCell = document.createElement('td');
    idCell.className = 'col-id';
    const idLink = document.createElement('button');
    idLink.type = 'button';
    idLink.className = 'link-button';
    idLink.dataset.detailsId = operation.id;
    idLink.textContent = operation.id;
    idLink.title = t('details.open');
    idCell.appendChild(idLink);
    row.appendChild(idCell);

    const typeCell = document.createElement('td');
    typeCell.className = 'col-type';
    const typeBadge = document.createElement('span');
    typeBadge.className = 'operation-type ' + operation.type.toLowerCase();
    typeBadge.textContent = operation.type;
    typeCell.appendChild(typeBadge);
    row.appendChild(typeCell);

    const statusCell = document.createElement('td');
    statusCell.className = 'col-status';
    const statusBadge = document.createElement('span');
    statusBadge.className = 'operation-status ' + operation.status.toLowerCase().replace('_', '-');
    statusBadge.textContent = formatOperationStatus(operation.status);
    statusCell.appendChild(statusBadge);
    const integration = buildIntegrationBadges(operation);
    if (integration) {
        statusCell.appendChild(integration);
    }
    row.appendChild(statusCell);

    const directoryCell = document.createElement('td');
    directoryCell.className = 'col-directory';
    const fullDirPath = getOperationDirectory(operation);
    const lastSegment = fullDirPath.split(/[\\/]/).filter(Boolean).pop() || fullDirPath;
    directoryCell.textContent = lastSegment;
    directoryCell.title = fullDirPath;
    const updateIds = operation.update_operation_ids || [];
    if (updateIds.length > 0) {
        // The catalog was changed after this PUSH; open its history
        const refs = document.createElement('button');
        refs.type = 'button';
        refs.className = 'link-button update-refs';
        refs.dataset.detailsId = operation.id;
        refs.textContent = t('details.updatedBy', { ids: updateIds.map(id => '#' + id).join(', ') });
        directoryCell.appendChild(refs);
    }
    row.appendChild(directoryCell);

    const userCell = document.createElement('td');
    userCell.className = 'col-user';
    userCell.textContent = operation.user_name || t('explorer.unknownUser');
    row.appendChild(userCell);

    const timestampCell = document.createElement('td');
    timestampCell.className = 'col-timestamp';
    timestampCell.textContent = formatDate(operation.created_at);
    timestampCell.title = formatDateTime(operation.created_at);
    row.appendChild(timestampCell);

    return row;
}

function getOperationDirectory(operation) {
    if (operation.type === 'PUSH') {
        return operation.source_path || operation.original_path || 'N/A';
    } else if (operation.type === 'PULL') {
        return operation.dest_path || operation.original_path || 'N/A';
    }
    return operation.source_path || 'N/A';
}

export function formatOperationStatus(status) {
    const keys = {
        PENDING: 'explorer.pending',
        IN_PROGRESS: 'explorer.inProgress',
        COMPLETED: 'explorer.completed',
        FAILED: 'explorer.failed',
        ROLLED_BACK: 'details.rolledBack'
    };
    return keys[status] ? t(keys[status]) : status;
}

/**
 * Short label for an operation's PIM delivery state.
 */
export function formatPimDelivery(pim) {
    if (pim.status === 'PENDING' && pim.attempts > 0) {
        return t('integration.pim.RETRYING', { attempts: pim.attempts });
    }
    return t('integration.pim.' + pim.status);
}

/**
 * Short label for a PUSH's image host synchronization state.
 */
export function formatRemoteSync(sync) {
    // A user stopped it; without cancelled_by a PULL cancelled it
    const status = sync.status === 'CANCELLED' && sync.cancelled_by ? 'STOPPED' : sync.status;
    return t('integration.sync.' + status, {
        synced: sync.synced_files,
        total: sync.total_files
    });
}

/**
 * Badges for PIM delivery and image host sync, or null when neither applies.
 * The tooltip carries the details (attempts, last error, missing files).
 */
export function buildIntegrationBadges(operation) {
    const pim = operation.pim_delivery;
    const sync = operation.remote_sync;
    if (!pim && !sync) return null;

    const wrap = document.createElement('div');
    wrap.className = 'integration-badges';

    if (pim) {
        const badge = document.createElement('span');
        badge.className = 'integration-badge pim-' + pim.status.toLowerCase()
            + (pim.status === 'PENDING' && pim.attempts > 0 ? ' retrying' : '');
        badge.textContent = formatPimDelivery(pim);
        const tip = [t('integration.attempts', { attempts: pim.attempts })];
        if (pim.tg_id) tip.push('tgId: ' + pim.tg_id);
        if (pim.delivered_at) tip.push(t('integration.deliveredAt', { time: formatDateTime(pim.delivered_at) }));
        if (pim.status === 'PENDING' && pim.attempts > 0 && pim.next_attempt_at) {
            tip.push(t('integration.nextAttempt', { time: formatDateTime(pim.next_attempt_at) }));
        }
        if (pim.cancelled_by) {
            tip.push(t('integration.stoppedTip', { user: pim.cancelled_by, time: formatDateTime(pim.cancelled_at) }));
        }
        if (pim.last_error && pim.status !== 'DELIVERED') tip.push(t('integration.lastError', { error: pim.last_error }));
        badge.title = tip.join('\n');
        wrap.appendChild(badge);
    }

    if (sync) {
        const badge = document.createElement('span');
        badge.className = 'integration-badge sync-' + sync.status.toLowerCase();
        badge.textContent = formatRemoteSync(sync);
        const missing = (sync.files || []).filter(f => !f.synced).map(f => f.name);
        const tip = [];
        if (missing.length > 0 && sync.status !== 'WAITING') {
            tip.push(t('integration.missingFiles', { files: missing.join(', ') }));
        }
        if (sync.cancelled_by) {
            tip.push(t('integration.stoppedTip', { user: sync.cancelled_by, time: formatDateTime(sync.cancelled_at) }));
        }
        if (sync.last_checked_at) tip.push(t('integration.lastChecked', { time: formatDateTime(sync.last_checked_at) }));
        if (sync.last_error) tip.push(t('integration.lastError', { error: sync.last_error }));
        badge.title = tip.join('\n');
        wrap.appendChild(badge);
    }

    return wrap;
}

export function updateOperationInQueueTable(operation) {
    const row = document.querySelector('#queue-table-body tr[data-operation-id="' + operation.id + '"]');
    if (row) {
        const newRow = createOperationTableRow(operation);
        row.replaceWith(newRow);
    } else {
        const tbody = document.getElementById('queue-table-body');
        if (tbody) {
            const newRow = createOperationTableRow(operation);
            tbody.insertBefore(newRow, tbody.firstChild);
        }
    }
}

export function getSelectedOperationId() {
    const selectedCheckbox = document.querySelector('#queue-table-body input[type="radio"]:checked');
    return selectedCheckbox ? parseInt(selectedCheckbox.value) : null;
}

export function showQueueLoading() {
    const loadingIndicator = document.getElementById('loading-queue');
    if (loadingIndicator) {
        loadingIndicator.classList.remove('hidden');
    }
}

export function hideQueueLoading() {
    const loadingIndicator = document.getElementById('loading-queue');
    if (loadingIndicator) {
        loadingIndicator.classList.add('hidden');
    }
}

export function filterDirectoriesOnly(files) {
    return files.filter(file => file.is_directory);
}

export function markDirectoryRows(paneId) {
    const tbody = document.getElementById('file-list-body-' + paneId);
    if (!tbody) return;

    const rows = tbody.querySelectorAll('tr');
    rows.forEach(row => {
        const isDirectory = row.dataset.isDirectory === 'true';
        if (isDirectory) {
            row.classList.add('directory');
        } else {
            row.classList.remove('directory');
        }
    });
}

export function updatePushButtonState(hasSelection) {
    const pushBtn = document.getElementById('push-btn');
    if (pushBtn) {
        pushBtn.disabled = !hasSelection;
    }
}

export function updatePullButtonState(hasSelection) {
    const pullBtn = document.getElementById('pull-btn');
    if (pullBtn) {
        pullBtn.disabled = !hasSelection;
    }
}

export function updateUpdateButtonState(hasSelection) {
    const updateBtn = document.getElementById('update-btn');
    if (updateBtn) {
        updateBtn.disabled = !hasSelection;
    }
}
