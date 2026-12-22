/**
 * Notices that RFM was updated while this page was open.
 *
 * The page remembers the version /health reports first. Once the server
 * reports another one, this page runs old code against a new API: a banner
 * asks for a reload, and api.js refuses to push, update or replace.
 */

import { API_BASE_URL } from './auth.js';
import { initI18n, isI18nReady, t } from './i18n.js';

const CHECK_INTERVAL_MS = 5 * 60 * 1000;
// Preflight is included so that a push stops before its checks, not after them
const CHANGES_CATALOGS = /^\/api\/operations\/(push|preflight|update|replace)(\/|$)/;

let loadedVersion = null;
let outdated = false;

/** Compare the server's version with the one this page was loaded with. */
export async function checkVersion() {
    if (outdated) return;
    let version;
    try {
        const response = await fetch(`${API_BASE_URL}/health`, { cache: 'no-store' });
        if (!response.ok) return;
        ({ version } = await response.json());
    } catch (error) {
        return; // unreachable, e.g. restarting: the next check decides
    }
    if (!version || version === 'unknown' || outdated) return;
    if (loadedVersion === null) {
        loadedVersion = version;
    } else if (version !== loadedVersion) {
        outdated = true;
        await showBanner();
    }
}

/** Throws when an outdated page is about to change a catalog. */
export function refuseIfOutdated(endpoint, method = 'GET') {
    if (outdated && method !== 'GET' && CHANGES_CATALOGS.test(endpoint)) {
        throw new Error(t('version.outdated'));
    }
}

async function showBanner() {
    if (!isI18nReady()) await initI18n();
    const banner = document.createElement('div');
    banner.id = 'version-banner';
    banner.className = 'version-banner';
    banner.setAttribute('role', 'alert');
    const text = document.createElement('span');
    text.dataset.i18n = 'version.outdated';
    text.textContent = t('version.outdated');
    const reload = document.createElement('button');
    reload.type = 'button';
    reload.className = 'btn btn-primary';
    reload.dataset.i18n = 'version.reload';
    reload.textContent = t('version.reload');
    reload.addEventListener('click', () => window.location.reload());
    banner.append(text, reload);
    document.body.appendChild(banner);
}

checkVersion();
setInterval(checkVersion, CHECK_INTERVAL_MS);
