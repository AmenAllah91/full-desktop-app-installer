const { contextBridge, ipcRenderer } = require('electron');

function subscribe(channel, callback) {
    const listener = (_event, state) => callback(state);
    ipcRenderer.on(channel, listener);
    return () => ipcRenderer.removeListener(channel, listener);
}

if (window.location.origin === 'http://localhost:4200') {
    const arg = process.argv.find(value => value.startsWith('--desktop-config='));
    if (arg) {
        try {
            const config = JSON.parse(Buffer.from(arg.slice('--desktop-config='.length), 'base64').toString('utf8'));
            for (const key of ['realm', 'TENANT']) localStorage.setItem(key, config.tenant);
            for (const key of ['GYM_BRANCH_ID', 'currentGymBranchId']) localStorage.setItem(key, config.gymBranchId);
        } catch (error) { console.error('Configuration Angular indisponible', error); }
    }
    subscribe('desktop:bridge-state', state => {
        window.dispatchEvent(new CustomEvent('yo-club-bridge-status', { detail: state }));
        window.dispatchEvent(new CustomEvent('yogym-bridge-status', { detail: state }));
    });
    contextBridge.exposeInMainWorld('yoclubPoste', {
        getState: () => ipcRenderer.invoke('poste-update:get'),
        checkNow: () => ipcRenderer.invoke('poste-update:check'),
        install: () => ipcRenderer.invoke('poste-update:install'),
        onState: callback => subscribe('poste-update-state', callback),
        getBridgeState: () => ipcRenderer.invoke('desktop:get-bridge'),
        onBridgeState: callback => subscribe('desktop:bridge-state', callback),
    });
} else if (window.location.protocol === 'file:' && window.location.pathname.endsWith('/injector.html')) {
    contextBridge.exposeInMainWorld('desktopConfiguration', {
        save: values => ipcRenderer.invoke('desktop:save-config', values),
    });
}
