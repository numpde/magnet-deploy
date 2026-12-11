globalThis.loadRDKit = (() => {
  let loading;
  return () => {
    if (!loading) {
      loading = (async () => {
        const base = 'https://cdn.jsdelivr.net/npm/@rdkit/rdkit@2026.9.3/dist/';
        if (!globalThis.initRDKitModule) {
          await new Promise((resolve, reject) => {
            const script = document.createElement('script');
            script.src = `${base}RDKit_minimal.js`;
            script.crossOrigin = 'anonymous';
            script.integrity = 'sha384-A2aVw/9NJmIGkU0hL+6EGZxDfqOTb+jXBHRcms54z2ez3MwsgGng3kaS68KwVNfn';
            script.onload = resolve;
            script.onerror = error => { script.remove(); reject(error); };
            document.head.append(script);
          });
        }
        return globalThis.initRDKitModule({ locateFile: file => base + file });
      })().catch(error => { loading = null; throw error; });
    }
    return loading;
  };
})();
