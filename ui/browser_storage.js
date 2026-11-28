export default function ({ data, parentElement, setStateValue }) {
    const host = parentElement.host ?? parentElement;
    if (data.snapshot === null) {
        if (host.workspaceLoaded) return;
        host.workspaceLoaded = true;
        try {
            const raw = localStorage.getItem(data.storage_key);
            setStateValue("loaded", { raw, error: false });
        } catch {
            setStateValue("loaded", { raw: null, error: true });
        }
        return;
    }
    try {
        if (localStorage.getItem(data.storage_key) !== data.snapshot) {
            localStorage.setItem(data.storage_key, data.snapshot);
        }
        if (host.workspaceStorageError) {
            setStateValue("storage_error", false);
            host.workspaceStorageError = false;
        }
    } catch {
        if (!host.workspaceStorageError) {
            setStateValue("storage_error", true);
            host.workspaceStorageError = true;
        }
    }
}
