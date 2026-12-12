const { app, BrowserWindow, dialog, ipcMain, Menu, net, Tray } = require('electron');
const { execFile, spawn } = require('node:child_process');
const { randomUUID } = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { createUpdater } = require('./updater');

const FRONTEND_URL = 'http://localhost:4200';
const FRONTEND_PROBE = 'http://127.0.0.1:4200/';
const BACKEND_PROBE = 'http://127.0.0.1:8081/';
const ICON = path.join(__dirname, 'resources', 'yoclub.ico');
const userData = path.join(app.getPath('appData'), 'YoGym');
fs.mkdirSync(userData, { recursive: true });
app.setPath('userData', userData);
const configPath = path.join(userData, 'config.json');
const healthInterval = 10000;
const startupGrace = 30000;
const failureLimit = 3;

let window;
let tray;
let config;
let updater;
let bridge;
let stopping;
let healthTimer;
let restartTimer;
let backoff = 1000;
let shuttingDown = false;
let recentCrashes = [];
let bridgeState = { state: 'stopped', detail: '', since: Date.now() };

function publishBridge(state, detail = '') {
    if (bridgeState.state === state && bridgeState.detail === detail) return;
    bridgeState = { state, detail, since: Date.now() };
    console.info('[Pont]', state, detail);
    if (isFrontend(window?.webContents.getURL())) {
        window.webContents.send('desktop:bridge-state', bridgeState);
    }
    refreshTray();
}

function bridgeExecutable() {
    const candidates = app.isPackaged
        ? [path.join(path.dirname(process.execPath), 'pythonApp.exe')]
        : [path.join(__dirname, '..', 'build-output', 'installer', 'pythonApp.exe'),
           path.join(process.cwd(), 'pythonApp.exe')];
    return candidates.find(file => fs.existsSync(file));
}

function scheduleRestart(reason) {
    if (shuttingDown || restartTimer) return;
    const now = Date.now();
    recentCrashes = recentCrashes.filter(timestamp => now - timestamp < 600000);
    recentCrashes.push(now);
    const delay = recentCrashes.length > 10 ? 60000 : backoff;
    backoff = Math.min(backoff * 2, 30000);
    publishBridge('restarting', reason + ' · nouvel essai dans ' + Math.ceil(delay / 1000) + ' s');
    restartTimer = setTimeout(() => {
        restartTimer = undefined;
        startBridge();
    }, delay);
}

function startBridge() {
    if (shuttingDown || bridge || stopping) return;
    const exe = bridgeExecutable();
    if (!exe) {
        publishBridge('fatal', 'pythonApp.exe introuvable');
        return;
    }

    const instance = randomUUID();
    const child = spawn(exe, [config.tenant, config.gymBranchId], {
        cwd: path.dirname(exe), windowsHide: true,
        detached: process.platform !== 'win32', stdio: ['ignore', 'pipe', 'pipe'],
        env: { ...process.env, DESKTOP_BRIDGE_INSTANCE: instance },
    });
    const session = { child, instance, started: Date.now(), failures: 0 };
    bridge = session;
    publishBridge('starting', 'Démarrage du service biométrique');
    child.stdout.on('data', data => console.info('[Python]', data.toString().trimEnd()));
    child.stderr.on('data', data => console.error('[Python]', data.toString().trimEnd()));
    const failed = reason => {
        if (bridge !== session) return;
        bridge = undefined;
        scheduleRestart(reason);
    };
    child.once('error', error => failed(error.message));
    child.once('close', (code, signal) => failed('Pont arrêté (' + (signal || code) + ')'));
}

function checkHealth() {
    const session = bridge;
    if (!session || shuttingDown || Date.now() - session.started < startupGrace) return;

    let finished = false;
    const fail = reason => {
        if (finished || bridge !== session || shuttingDown) return;
        finished = true;
        session.failures++;
        if (session.failures < failureLimit) {
            publishBridge('unhealthy', reason);
            return;
        }
        stopBridge().then(stopped => {
            if (stopped) scheduleRestart(reason);
            else publishBridge('unhealthy', 'Impossible d’arrêter le pont existant');
        });
    };

    const req = http.get('http://127.0.0.1:9998/health', { timeout: 4000 }, response => {
        let body = '';
        response.setEncoding('utf8');
        response.on('data', chunk => {
            body += chunk;
            if (body.length > 16384) req.destroy(new Error('Réponse de santé trop grande'));
        });
        response.on('error', error => fail(error.message));
        response.on('end', () => {
            if (finished || bridge !== session || shuttingDown) return;
            let health;
            try { health = JSON.parse(body); } catch { /* réponse invalide */ }
            if (response.statusCode !== 200 || health?.instance !== session.instance || health.status !== 'ok') {
                fail(health?.instance === session.instance ? 'Le pont ne répond pas correctement'
                    : 'Le port 9998 ne répond pas pour ce pont');
                return;
            }
            finished = true;
            session.failures = 0;
            backoff = 1000;
            recentCrashes = [];
            publishBridge('healthy', health.machinesConnected + '/' + health.machinesTotal + ' machine(s) connectée(s)');
        });
    });
    req.on('timeout', () => req.destroy(new Error('Délai de réponse du pont dépassé')));
    req.on('error', error => fail(error.message));
}

function stopBridge() {
    if (stopping) return stopping;
    const session = bridge;
    bridge = undefined;
    if (!session?.child.pid) return Promise.resolve(true);

    const pid = session.child.pid;
    stopping = new Promise(resolve => {
        if (process.platform === 'win32') {
            execFile('taskkill.exe', ['/PID', String(pid), '/T', '/F'],
                { windowsHide: true, timeout: 5000 }, error => {
                    const childExited = session.child.exitCode !== null || session.child.signalCode !== null;
                    resolve(!error || childExited);
                });
        } else {
            try { process.kill(-pid, 'SIGTERM'); } catch { /* déjà arrêté */ }
            resolve(true);
        }
    }).then(stopped => {
        if (!stopped && !shuttingDown) bridge = session;
        return stopped;
    }).finally(() => { stopping = undefined; });
    return stopping;
}

function isFrontend(url) {
    try { return new URL(url).origin === FRONTEND_URL; } catch { return false; }
}

function isFrontendEvent(event) {
    return window && !window.isDestroyed() && event.sender === window.webContents
        && event.senderFrame?.parent === null && isFrontend(event.senderFrame.url);
}

function normalizeConfig(value) {
    const tenant = String(value?.tenant ?? '').trim();
    const gymBranchId = String(value?.gymBranchId ?? '').trim();
    return /^[a-z0-9][a-z0-9_.-]{0,63}$/i.test(tenant) && /^\d{1,18}$/.test(gymBranchId)
        ? { tenant, gymBranchId } : null;
}

function readConfig() {
    try { return normalizeConfig(JSON.parse(fs.readFileSync(configPath, 'utf8'))); }
    catch (error) {
        if (error.code !== 'ENOENT') console.warn('Configuration du poste illisible', error.message);
        return null;
    }
}

function promptConfig() {
    const prompt = new BrowserWindow({
        width: 420, height: 300, resizable: false, icon: ICON,
        webPreferences: { preload: path.join(__dirname, 'preload.js'), sandbox: true, contextIsolation: true },
    });
    let submitted = false;
    ipcMain.handle('desktop:save-config', (event, values) => {
        if (event.sender !== prompt.webContents || event.senderFrame?.parent !== null) {
            return 'Fenêtre de configuration invalide.';
        }
        const identity = normalizeConfig(values);
        if (!identity) return 'Vérifie le tenant et le numéro de salle.';
        try {
            fs.mkdirSync(userData, { recursive: true });
            fs.writeFileSync(configPath, JSON.stringify(identity, null, 2));
        } catch (error) {
            console.error('Enregistrement de la configuration impossible', error);
            return 'Impossible de sauvegarder la configuration du poste.';
        }
        submitted = true;
        setImmediate(() => {
            launch(identity);
            prompt.close();
        });
        return null;
    });
    prompt.once('closed', () => {
        ipcMain.removeHandler('desktop:save-config');
        if (!submitted) app.quit();
    });
    prompt.loadFile(path.join(__dirname, 'injector.html')).catch(error => {
        console.error('Ouverture de la configuration impossible', error);
        prompt.close();
    });
}

function showWindow() {
    if (window?.isMinimized()) window.restore();
    window?.show();
    window?.focus();
}

function checkStartupService(url, isReady) {
    return new Promise(resolve => {
        const request = http.get(url, { signal: AbortSignal.timeout(1500) }, response => {
            const ready = isReady(response);
            response.destroy();
            resolve(ready);
        });
        request.once('error', () => resolve(false));
    });
}

async function loadFrontendWhenReady(target) {
    const isOpen = () => !shuttingDown && !target.isDestroyed();
    const showStartup = () => target.loadFile(path.join(__dirname, 'startup.html'));

    await showStartup();
    while (isOpen()) {
        const [frontendReady, backendReady] = await Promise.all([
            checkStartupService(FRONTEND_PROBE, response =>
                response.statusCode === 200 && /^text\/html\b/i.test(response.headers['content-type'] ?? '')),
            // Spring Security may answer 401 or 403 at the API root.
            checkStartupService(BACKEND_PROBE, response =>
                response.statusCode >= 200 && response.statusCode < 500),
        ]);
        if (!isOpen()) return;
        if (frontendReady && backendReady) {
            try {
                await target.loadURL(FRONTEND_URL);
                return;
            } catch (error) {
                if (!isOpen()) return;
                console.warn('Chargement du frontend à réessayer', error.message);
                await showStartup();
            }
        }
        await new Promise(resolve => setTimeout(resolve, 750));
    }
}

function createWindow() {
    window = new BrowserWindow({
        width: 1920, height: 1200, icon: ICON, backgroundColor: '#ffffff',
        webPreferences: {
            preload: path.join(__dirname, 'preload.js'),
            sandbox: true, contextIsolation: true, nodeIntegration: false,
            additionalArguments: ['--desktop-config=' + Buffer.from(JSON.stringify(config)).toString('base64')],
        },
    });
    window.webContents.on('did-finish-load', () => {
        if (isFrontend(window.webContents.getURL())) {
            window.webContents.send('desktop:bridge-state', bridgeState);
            if (updater) window.webContents.send('poste-update-state', updater.state());
        }
    });
    window.once('closed', () => { window = undefined; });
    loadFrontendWhenReady(window).catch(error => {
        if (!shuttingDown && window) console.error('Écran de démarrage indisponible', error);
    });
}

function getUpdateOrigin() {
    const envPath = path.join(path.dirname(process.execPath), '.env');
    const fileValue = () => {
        try { return fs.readFileSync(envPath, 'utf8').match(/^DESKTOP_UPDATE_BASE_URL\s*=\s*(.+)$/m)?.[1]; }
        catch { return undefined; }
    };
    const raw = process.env.DESKTOP_UPDATE_BASE_URL ?? fileValue();
    if (!raw) return null;
    try {
        const url = new URL(raw.trim().replace(/^["']|["']$/g, ''));
        if (url.protocol === 'https:' && !url.username && !url.password
                && url.pathname === '/' && !url.search && !url.hash) return url.origin;
    } catch { /* valeur invalide */ }
    console.warn('DESKTOP_UPDATE_BASE_URL doit être une origine HTTPS.');
    return null;
}

async function confirmAndInstall() {
    const state = updater?.state();
    if (state?.status !== 'ready') return { started: false, error: 'NOT_READY' };
    const options = {
        type: 'question', buttons: ['Installer', 'Annuler'], defaultId: 1, cancelId: 1,
        title: 'Mise à jour du poste', message: 'Installer Yo Club ' + state.version + ' ?',
        detail: 'Le pont biométrique sera interrompu pendant l’installation.',
    };
    const { response } = window ? await dialog.showMessageBox(window, options) : await dialog.showMessageBox(options);
    if (response !== 0) return { started: false, error: 'CANCELLED' };
    const result = await updater.install({ appExe: process.execPath, pid: process.pid });
    if (result.started) app.quit();
    return result;
}

function refreshTray() {
    if (!tray || tray.isDestroyed()) return;
    const state = updater?.state();
    const label = state?.status === 'ready' ? 'Mise à jour ' + state.version + ' prête'
        : state?.status === 'downloading' ? 'Téléchargement ' + state.progress + ' %'
        : updater ? 'Mise à jour · ' + state.status : 'Canal de mise à jour non configuré';
    tray.setToolTip('Yo Club ' + app.getVersion() + ' · ' + bridgeState.state);
    tray.setContextMenu(Menu.buildFromTemplate([
        { label: 'Pont · ' + bridgeState.state, enabled: false },
        { label, enabled: false },
        { label: 'Rechercher une mise à jour', enabled: Boolean(updater),
          click: () => updater.check() },
        { label: 'Installer la mise à jour', enabled: state?.status === 'ready',
          click: () => confirmAndInstall().catch(error => console.error(error)) },
        { type: 'separator' },
        { label: 'Afficher Yo Club', click: showWindow },
        { label: 'Quitter', click: () => app.quit() },
    ]));
}

function launch(identity) {
    config = identity;
    createWindow();
    try {
        tray = new Tray(ICON);
        tray.on('click', showWindow);
    } catch (error) { console.warn('Icône de notification indisponible', error.message); }
    const baseUrl = app.isPackaged && process.platform === 'win32' ? getUpdateOrigin() : null;
    if (baseUrl) {
        updater = createUpdater({
            baseUrl, tenant: config.tenant, currentVersion: app.getVersion(),
            updatesDir: path.join(userData, 'updates'), fetch: net.fetch.bind(net), spawn,
            onState: state => {
                if (isFrontend(window?.webContents.getURL())) window.webContents.send('poste-update-state', state);
                refreshTray();
            },
            log: console.info,
        });
        updater.start();
    }
    refreshTray();
    startBridge();
    healthTimer = setInterval(checkHealth, healthInterval);
}

if (!app.requestSingleInstanceLock()) {
    app.quit();
} else {
    app.on('second-instance', showWindow);
    app.whenReady().then(() => {
        ipcMain.handle('desktop:get-bridge', event => isFrontendEvent(event) ? bridgeState : null);
        ipcMain.handle('poste-update:get', event => isFrontendEvent(event) ? updater?.state() ?? { status: 'disabled' } : null);
        ipcMain.handle('poste-update:check', event => isFrontendEvent(event) ? updater?.check() ?? null : null);
        ipcMain.handle('poste-update:install', event =>
            isFrontendEvent(event) ? confirmAndInstall() : { started: false, error: 'FORBIDDEN' });
        const identity = readConfig();
        if (identity) launch(identity);
        else promptConfig();
    });

    app.on('window-all-closed', () => app.quit());
    app.on('before-quit', event => {
        if (shuttingDown) {
            event.preventDefault();
            return;
        }
        shuttingDown = true;
        event.preventDefault();
        clearInterval(healthTimer);
        clearTimeout(restartTimer);
        updater?.stop();
        stopBridge().then(stopped => app.exit(stopped ? 0 : 1));
    });
    for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => app.quit());
}
