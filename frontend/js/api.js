/**
 * API Module
 * Handles all API calls and WebSocket connections
 */

import { getToken, getApiBaseUrl, redirectToLogin } from './auth.js';
import { checkVersion, refuseIfOutdated } from './version.js';

const API_BASE_URL = getApiBaseUrl();
const WS_BASE_URL = API_BASE_URL.replace('http', 'ws');

// WebSocket connection
let wsConnection = null;
let wsReconnectTimer = null;
let wsEventHandlers = [];

/**
 * Make authenticated API request
 * @param {string} endpoint - API endpoint
 * @param {Object} options - Fetch options
 * @param {boolean} [options.raw] - return the fetch Response instead of its JSON (downloads)
 * @param {boolean} [passwordConfirmed] - internal: already retried after a password confirmation
 * @returns {Promise<any>}
 */
export async function apiRequest(endpoint, options = {}, passwordConfirmed = false) {
    const token = getToken();
    if (!token) {
        redirectToLogin();
        throw new Error('Not authenticated');
    }
    refuseIfOutdated(endpoint, options.method);

    const defaultHeaders = { 'Authorization': `Bearer ${token}` };
    // For a form the browser sets the type itself, with the boundary
    if (!(options.body instanceof FormData)) defaultHeaders['Content-Type'] = 'application/json';

    const { raw, ...fetchOptions } = options;
    const response = await fetch(`${API_BASE_URL}${endpoint}`, {
        ...fetchOptions,
        headers: {
            ...defaultHeaders,
            ...options.headers
        }
    });

    // Handle unauthorized: the session expired or was ended
    if (response.status === 401) {
        redirectToLogin();
        throw new Error('Unauthorized');
    }

    // Admin changes to system settings need a recent password confirmation:
    // ask for it, then send the same request again
    if (response.status === 403) {
        const body = await response.clone().json().catch(() => ({}));
        if (body.error?.code === 'reauth_required' && !passwordConfirmed) {
            const { confirmPassword, notConfirmedError } = await import('./reauth.js');
            if (await confirmPassword()) {
                return apiRequest(endpoint, options, true);
            }
            throw notConfirmedError();
        }
    }

    // Handle errors
    if (!response.ok) {
        throw await errorFromResponse(response);
    }

    if (raw) {
        return response;
    }

    if (response.status === 204) {
        return null;
    }

    // Return JSON response
    return await response.json();
}

/**
 * POST ``body`` and save the file the API answers with (e.g. an XLSX report).
 * @param {string} endpoint - API endpoint
 * @param {Object} body - JSON request body
 * @returns {Promise<{filename: string, headers: Headers}>}
 */
export async function apiDownload(endpoint, body) {
    const response = await apiRequest(endpoint, { method: 'POST', body: JSON.stringify(body), raw: true });
    const blob = await response.blob();
    const disposition = response.headers.get('Content-Disposition') || '';
    const match = /filename\*=UTF-8''([^;]+)/i.exec(disposition) || /filename="([^"]+)"/i.exec(disposition);
    const filename = match ? decodeURIComponent(match[1]) : 'download.xlsx';

    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    return { filename, headers: response.headers };
}

/**
 * Build an Error from a failed API response.
 *
 * HTTPException bodies are {"error": detail} (the API's exception handler);
 * request validation errors keep FastAPI's {"detail": [...]}. Structured
 * failures (e.g. PUSH/UPDATE validation) carry an object: it is attached as
 * error.detail for the caller to render via i18n.
 *
 * @param {Response} response
 * @returns {Promise<Error>}
 */
async function errorFromResponse(response) {
    const errorData = await response.json().catch(() => ({}));
    const detail = errorData.error ?? errorData.detail;
    let errorMessage = `Request failed with status ${response.status}`;
    if (Array.isArray(detail)) {
        errorMessage = detail.map(err => {
            const field = err.loc ? err.loc.slice(-1)[0] : 'unknown';
            return `${field}: ${err.msg}`;
        }).join(', ');
    } else if (detail && typeof detail === 'object') {
        errorMessage = detail.error || 'validation_failed';
    } else if (detail) {
        errorMessage = detail;
    }
    const error = new Error(errorMessage);
    error.status = response.status;
    if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
        error.detail = detail;
    }
    return error;
}

/**
 * List files in a directory
 * @param {string} path - Directory path
 * @param {number} offset - Pagination offset
 * @param {number} limit - Pagination limit
 * @param {number} workerId - Worker ID (defaults to 1 for VF redesign)
 * @returns {Promise<Array>}
 */
export async function listFiles(path, offset = 0, limit = 50, workerId = 1) {
    const params = new URLSearchParams({
        worker_id: workerId.toString(),
        path,
        offset: offset.toString(),
        limit: limit.toString()
    });
    const response = await apiRequest(`/api/files/list?${params}`);
    return response.items || [];
}

/**
 * Search files recursively
 * @param {string} path - Base path to search
 * @param {string} pattern - Search pattern
 * @param {number} workerId - Worker ID (defaults to 1 for VF redesign)
 * @returns {Promise<Array>}
 */
export async function searchFiles(path, pattern, workerId = 1) {
    const params = new URLSearchParams({
        worker_id: workerId.toString(),
        path,
        query: pattern  // Backend expects 'query' not 'pattern'
    });
    const response = await apiRequest(`/api/files/search?${params}`);
    return response.results || [];
}

/**
 * Create a new directory
 * @param {string} path - Directory path to create
 * @returns {Promise<Object>}
 */
export async function createDirectory(path) {
    return await apiRequest('/api/files/mkdir', {
        method: 'POST',
        body: JSON.stringify({ path })
    });
}

/**
 * Rename a file or directory
 * @param {string} oldPath - Current path
 * @param {string} newPath - New path
 * @returns {Promise<Object>}
 */
export async function renameFile(oldPath, newPath) {
    return await apiRequest('/api/files/rename', {
        method: 'POST',
        body: JSON.stringify({ old_path: oldPath, new_path: newPath })
    });
}

/**
 * Delete files or directories
 * @param {Array<string>} paths - Array of paths to delete
 * @returns {Promise<Object>}
 */
export async function deleteFiles(paths) {
    return await apiRequest('/api/files/delete', {
        method: 'POST',
        body: JSON.stringify({ paths })
    });
}

/**
 * Copy files from source to destination
 * @param {Array<string>} sourcePaths - Array of source paths
 * @param {string} destPath - Destination directory path
 * @returns {Promise<Object>}
 */
export async function copyFiles(sourcePaths, destPath) {
    return await apiRequest('/api/files/copy', {
        method: 'POST',
        body: JSON.stringify({
            source_paths: sourcePaths,
            dest_path: destPath
        })
    });
}

/**
 * Move files from source to destination
 * @param {Array<string>} sourcePaths - Array of source paths
 * @param {string} destPath - Destination directory path
 * @returns {Promise<Object>}
 */
export async function moveFiles(sourcePaths, destPath) {
    return await apiRequest('/api/files/move', {
        method: 'POST',
        body: JSON.stringify({
            source_paths: sourcePaths,
            dest_path: destPath
        })
    });
}

/**
 * VF REDESIGN: Push operation - Copy directory to PATH_B and archive to PATH_C
 * @param {string} sourcePath - Source directory path (from Path A)
 * @param {number} workerId - Worker ID to execute operation
 * @returns {Promise<Object>}
 */
export async function pushOperation(sourcePath, workerId) {
    return await apiRequest('/api/operations/push', {
        method: 'POST',
        body: JSON.stringify({
            source_path: sourcePath,
            worker_id: workerId
        })
    });
}

/**
 * VF REDESIGN: Batch push operation - Copy directories to PATH_B and archive to PATH_C
 * @param {Array<string>} sourcePaths - Source directory paths (from Path A)
 * @param {number} workerId - Worker ID to execute operation
 * @param {number[]} acceptWarnings - Image validation runs whose warnings the user confirmed
 * @returns {Promise<Object>}
 */
export async function pushOperationBatch(sourcePaths, workerId, acceptWarnings = []) {
    return await apiRequest('/api/operations/push/batch', {
        method: 'POST',
        body: JSON.stringify({
            source_paths: sourcePaths,
            worker_id: workerId,
            accept_warnings: acceptWarnings
        })
    });
}

/**
 * Get PUSH operation settings for confirmation dialog
 * @returns {Promise<Object>} { flatten, archive, only_photos, ignore_masks }
 */
export async function getPushSettings() {
    return await apiRequest('/api/config/push-settings');
}

/**
 * VF REDESIGN: Pull operation - Revert PUSH by copying from PATH_B to original location
 * @param {number} operationId - ID of the original PUSH operation to revert
 * @param {number} workerId - Worker ID to execute operation
 * @returns {Promise<Object>}
 */
export async function pullOperation(operationId, workerId) {
    return await apiRequest('/api/operations/pull', {
        method: 'POST',
        body: JSON.stringify({
            operation_id: operationId,
            worker_id: workerId
        })
    });
}

/**
 * Dry-run the PUSH validation gates without performing an operation.
 * Returns 200 with ok:false on rejection, so this never throws for a
 * validation failure - only for transport problems.
 * @param {string} sourcePath - Candidate directory (Path A)
 * @param {number} workerId - Worker ID
 * @param {string} scope - 'push' or 'replace': which image rules apply
 * @returns {Promise<Object>} { ok, catalog, content, images }
 */
export async function preflightCatalog(sourcePath, workerId, scope = 'push') {
    return await apiRequest('/api/operations/preflight', {
        method: 'POST',
        body: JSON.stringify({
            source_path: sourcePath,
            worker_id: workerId,
            scope
        })
    });
}

/**
 * UPDATE operation - move, rename or delete entries inside a pushed catalog.
 * @param {string} catalogPath - Catalog path in Path B (e.g. "B:/NAME")
 * @param {number} workerId - Worker ID
 * @param {Array<Object>} actions - [{action:'rename'|'move'|'delete', source, dest}]
 * @returns {Promise<Object>}
 */
export async function updateOperation(catalogPath, workerId, pushOperationId, actions) {
    return await apiRequest('/api/operations/update', {
        method: 'POST',
        body: JSON.stringify({
            catalog_path: catalogPath,
            worker_id: workerId,
            push_operation_id: pushOperationId,
            actions: actions
        })
    });
}

/**
 * Upload a file for an UPDATE replace/add action.
 * Uses XMLHttpRequest because fetch cannot report upload progress.
 * @param {File} file
 * @param {Function} [onProgress] - called with 0-100
 * @returns {Promise<Object>} { id, original_filename, size_bytes, sha256, expires_at }
 */
export function uploadUpdateFile(file, onProgress) {
    return new Promise((resolve, reject) => {
        const form = new FormData();
        form.append('file', file, file.name);

        const xhr = new XMLHttpRequest();
        xhr.open('POST', `${API_BASE_URL}/api/uploads`);
        xhr.setRequestHeader('Authorization', `Bearer ${getToken()}`);
        xhr.responseType = 'json';
        if (onProgress) {
            xhr.upload.addEventListener('progress', (e) => {
                if (e.lengthComputable) onProgress(Math.round((e.loaded / e.total) * 100));
            });
        }
        xhr.addEventListener('load', async () => {
            if (xhr.status === 401) {
                redirectToLogin();
                reject(new Error('Unauthorized'));
            } else if (xhr.status >= 200 && xhr.status < 300) {
                resolve(xhr.response);
            } else {
                const body = new Response(JSON.stringify(xhr.response || {}), { status: xhr.status });
                reject(await errorFromResponse(body));
            }
        });
        xhr.addEventListener('error', () => reject(new Error('Network error during upload')));
        xhr.send(form);
    });
}

/**
 * Discard an upload that was not used (best-effort; unused uploads also expire).
 * @param {string} uploadId
 */
export async function discardUpload(uploadId) {
    return await apiRequest(`/api/uploads/${encodeURIComponent(uploadId)}`, { method: 'DELETE' });
}

/**
 * Operation with its linked PUSH / UPDATEs / PULL, for the details view.
 * @param {number} operationId
 * @returns {Promise<Object>} { operation, push, updates, pull }
 */
export async function getOperationDetails(operationId) {
    return await apiRequest(`/api/operations/${operationId}/details`);
}

/**
 * Send an operation's PIM event again now (failed, or waiting for a retry)
 * @param {number} operationId - Operation ID
 * @returns {Promise<Object>} PIM delivery state
 */
export async function retryPimDelivery(operationId) {
    return await apiRequest(`/api/operations/${operationId}/pim/retry`, { method: 'POST' });
}

/**
 * Stop an operation's PIM notification that is waiting to be sent or retrying
 * @param {number} operationId - Operation ID
 * @returns {Promise<Object>} PIM delivery state
 */
export async function stopPimDelivery(operationId) {
    return await apiRequest(`/api/operations/${operationId}/pim/stop`, { method: 'POST' });
}

/**
 * Stop a PUSH's image host check that is waiting for PIM or checking
 * @param {number} operationId - PUSH operation ID
 * @returns {Promise<Object>} Remote sync state
 */
export async function stopRemoteSync(operationId) {
    return await apiRequest(`/api/operations/${operationId}/remote-sync/stop`, { method: 'POST' });
}

/**
 * Check a PUSH's images on the image host again now
 * @param {number} operationId - PUSH operation ID
 * @returns {Promise<Object>} Remote sync state
 */
export async function recheckRemoteSync(operationId) {
    return await apiRequest(`/api/operations/${operationId}/remote-sync/recheck`, { method: 'POST' });
}

/**
 * Get operation status
 * @param {string} operationId - Operation ID
 * @returns {Promise<Object>}
 */
export async function getOperationStatus(operationId) {
    return await apiRequest(`/api/operations/status/${operationId}`);
}

/**
 * Get operation history (VF REDESIGN: Returns all operations with filters)
 * @param {Object} filters - Filter options { limit, offset, operation_type, status }
 * @returns {Promise<Array>}
 */
export async function getOperationHistory(filters = {}) {
    const { limit = 100, offset = 0, operation_type = null, status = null } = filters;
    let params = `?limit=${limit}&offset=${offset}`;
    if (operation_type) params += `&operation_type=${operation_type}`;
    if (status) params += `&status=${status}`;
    return await apiRequest(`/api/operations/history${params}`);
}

/**
 * Search operations using Elasticsearch
 * @param {Object} params - Search parameters { q, limit, offset, operation_type, status, sort_by, sort_order }
 * @returns {Promise<Object>} - Returns { total, operations, offset, limit }
 */
export async function searchOperations(params = {}) {
    const { q = '', limit = 50, offset = 0, operation_type = null, status = null, sort_by = 'created_at', sort_order = 'desc' } = params;
    let queryParams = `?limit=${limit}&offset=${offset}&sort_by=${sort_by}&sort_order=${sort_order}`;
    if (q) queryParams += `&q=${encodeURIComponent(q)}`;
    if (operation_type) queryParams += `&operation_type=${operation_type}`;
    if (status) queryParams += `&status=${status}`;
    return await apiRequest(`/api/operations/search${queryParams}`);
}

/**
 * Get list of operations (legacy - kept for compatibility)
 * @param {string} status - Filter by status (optional)
 * @returns {Promise<Array>}
 */
export async function getOperations(status = null) {
    return await getOperationHistory({ status });
}

/**
 * Cancel an operation
 * @param {string} operationId - Operation ID
 * @returns {Promise<Object>}
 */
export async function cancelOperation(operationId) {
    return await apiRequest(`/api/operations/cancel/${operationId}`, {
        method: 'POST'
    });
}

// ==========================================
// Admin API endpoints
// ==========================================

/**
 * Get all users (admin only)
 * @returns {Promise<Array>}
 */
export async function getUsers() {
    return await apiRequest('/api/admin/users');
}

/**
 * Create a new user (admin only)
 * @param {Object} userData - User data
 * @returns {Promise<Object>}
 */
export async function createUser(userData) {
    return await apiRequest('/api/admin/users', {
        method: 'POST',
        body: JSON.stringify(userData)
    });
}

/**
 * Update user (admin only)
 * @param {string} userId - User ID
 * @param {Object} userData - Updated user data
 * @returns {Promise<Object>}
 */
export async function updateUser(userId, userData) {
    return await apiRequest(`/api/admin/users/${userId}`, {
        method: 'PUT',
        body: JSON.stringify(userData)
    });
}

/**
 * Delete user (admin only)
 * @param {string} userId - User ID
 * @returns {Promise<Object>}
 */
export async function deleteUser(userId) {
    return await apiRequest(`/api/admin/users/${userId}`, {
        method: 'DELETE'
    });
}

/**
 * List active workers (available to all authenticated users)
 * @returns {Promise<Array>}
 */
export async function listActiveWorkers() {
    return await apiRequest('/api/workers/list');
}

/**
 * Get all workers (admin only)
 * @returns {Promise<Array>}
 */
export async function getWorkers() {
    return await apiRequest('/api/admin/workers');
}

/**
 * Approve a pending worker (admin only)
 * @param {string} workerId - Worker ID
 * @returns {Promise<Object>}
 */
export async function approveWorker(workerId) {
    return await apiRequest(`/api/admin/workers/${workerId}/approve`, {
        method: 'POST'
    });
}

/**
 * Reject a pending worker (admin only)
 * @param {string} workerId - Worker ID
 * @returns {Promise<Object>}
 */
export async function rejectWorker(workerId) {
    return await apiRequest(`/api/admin/workers/${workerId}`, {
        method: 'DELETE'
    });
}

/**
 * Remove a worker (admin only)
 * @param {string} workerId - Worker ID
 * @returns {Promise<Object>}
 */
export async function removeWorker(workerId) {
    return await apiRequest(`/api/admin/workers/${workerId}`, {
        method: 'DELETE'
    });
}

/**
 * Get system configuration (admin only)
 * @returns {Promise<Object>}
 */
export async function getConfig() {
    return await apiRequest('/api/admin/config');
}

/**
 * Update system configuration (admin only)
 * @param {Object} config - Configuration data
 * @returns {Promise<Object>}
 */
export async function updateConfig(config) {
    return await apiRequest('/api/admin/config', {
        method: 'PUT',
        body: JSON.stringify(config)
    });
}

/**
 * Get system logs (admin only)
 * @param {Object} params - Query parameters (level, search, offset, limit)
 * @returns {Promise<Array>}
 */
export async function getLogs(params = {}) {
    const queryParams = new URLSearchParams();
    if (params.level) queryParams.append('level', params.level);
    if (params.search) queryParams.append('search', params.search);
    if (params.offset !== undefined) queryParams.append('offset', params.offset.toString());
    if (params.limit !== undefined) queryParams.append('limit', params.limit.toString());

    const query = queryParams.toString();
    return await apiRequest(`/api/admin/logs${query ? '?' + query : ''}`);
}

// ==========================================
// WebSocket Management
// ==========================================

/**
 * Connect to WebSocket for real-time updates
 * @returns {Promise<void>}
 */
export async function connectWebSocket() {
    const token = getToken();
    if (!token) {
        console.warn('Cannot connect WebSocket: Not authenticated');
        return;
    }

    // Close existing connection
    if (wsConnection) {
        wsConnection.close();
    }

    try {
        // Connect to WebSocket endpoint with token
        wsConnection = new WebSocket(`${WS_BASE_URL}/ws/operations?token=${token}`);

        wsConnection.onopen = () => {
            console.log('WebSocket connected');
            // A deploy restarts the API, which drops this connection
            checkVersion();
            // Clear reconnect timer
            if (wsReconnectTimer) {
                clearTimeout(wsReconnectTimer);
                wsReconnectTimer = null;
            }
        };

        wsConnection.onmessage = (event) => {
            try {
                const data = JSON.parse(event.data);
                // Dispatch event to all registered handlers
                wsEventHandlers.forEach(handler => {
                    try {
                        handler(data);
                    } catch (error) {
                        console.error('Error in WebSocket event handler:', error);
                    }
                });
            } catch (error) {
                console.error('Error parsing WebSocket message:', error);
            }
        };

        wsConnection.onerror = (error) => {
            console.error('WebSocket error:', error);
        };

        wsConnection.onclose = (event) => {
            console.log('WebSocket disconnected');
            wsConnection = null;

            // 1008: the server refused the token (expired or invalid)
            if (event.code === 1008) {
                redirectToLogin();
                return;
            }

            // Attempt to reconnect after 5 seconds
            if (!wsReconnectTimer) {
                wsReconnectTimer = setTimeout(() => {
                    console.log('Attempting to reconnect WebSocket...');
                    connectWebSocket();
                }, 5000);
            }
        };

    } catch (error) {
        console.error('Error connecting WebSocket:', error);
    }
}

/**
 * Disconnect WebSocket
 */
export function disconnectWebSocket() {
    if (wsConnection) {
        wsConnection.close();
        wsConnection = null;
    }

    if (wsReconnectTimer) {
        clearTimeout(wsReconnectTimer);
        wsReconnectTimer = null;
    }
}

/**
 * Register WebSocket event handler
 * @param {Function} handler - Event handler function
 * @returns {Function} Unregister function
 */
export function onWebSocketEvent(handler) {
    wsEventHandlers.push(handler);

    // Return unregister function
    return () => {
        const index = wsEventHandlers.indexOf(handler);
        if (index > -1) {
            wsEventHandlers.splice(index, 1);
        }
    };
}

/**
 * Check if WebSocket is connected
 * @returns {boolean}
 */
export function isWebSocketConnected() {
    return wsConnection && wsConnection.readyState === WebSocket.OPEN;
}

// ==========================================
// Polling fallback for real-time updates
// ==========================================

let pollingInterval = null;

/**
 * Start polling for operation updates (fallback if WebSocket not available)
 * @param {Function} callback - Callback function to handle updates
 * @param {number} interval - Polling interval in milliseconds (default: 5000)
 */
export function startPolling(callback, interval = 5000) {
    if (pollingInterval) {
        stopPolling();
    }

    pollingInterval = setInterval(async () => {
        try {
            const operations = await getOperations('in_progress');
            callback(operations);
        } catch (error) {
            console.error('Polling error:', error);
        }
    }, interval);
}

/**
 * Stop polling
 */
export function stopPolling() {
    if (pollingInterval) {
        clearInterval(pollingInterval);
        pollingInterval = null;
    }
}

// =============================================================================
// User Preferences API
// =============================================================================

/**
 * Get current user's preferences
 * @returns {Promise<Object>}
 */
export async function getPreferences() {
    return await apiRequest('/api/preferences/me');
}

/**
 * Update current user's preferences
 * @param {Object} preferences - Preferences to update
 * @returns {Promise<Object>}
 */
export async function updatePreferences(preferences) {
    return await apiRequest('/api/preferences/me', {
        method: 'PUT',
        body: JSON.stringify(preferences)
    });
}

/**
 * Reset preferences to defaults
 * @returns {Promise<Object>}
 */
export async function resetPreferences() {
    return await apiRequest('/api/preferences/me', {
        method: 'DELETE'
    });
}

/**
 * API object with convenience methods for HTTP requests
 */
export const API = {
    async get(endpoint) {
        return await apiRequest(endpoint, { method: 'GET' });
    },

    async post(endpoint, data = {}) {
        return await apiRequest(endpoint, {
            method: 'POST',
            body: JSON.stringify(data)
        });
    },

    async put(endpoint, data = {}) {
        return await apiRequest(endpoint, {
            method: 'PUT',
            body: JSON.stringify(data)
        });
    },

    async delete(endpoint) {
        return await apiRequest(endpoint, { method: 'DELETE' });
    }
};
