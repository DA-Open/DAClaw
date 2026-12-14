'use strict';

const errors = new Set([
  'config', 'network', 'signature', 'manifest', 'expired', 'incompatible',
  'rollback', 'integrity', 'staging', 'download', 'handoff',
]);
const busy = new Set(['checking', 'downloading', 'installing']);

function createUpdateUi({ updater, startInstaller, onState, initial }) {
  let state = initial;
  const { currentVersion } = initial;

  function set(status, offer = {}) {
    state = { status, currentVersion, ...offer };
    onState(state);
    return state;
  }

  function failed(problem) {
    return set(errors.has(problem?.code) ? problem.code : 'handoff');
  }

  return {
    status: () => state,
    async check() {
      if (busy.has(state.status)) return state;
      set('checking');
      try {
        const result = await updater.check();
        return result.status === 'available'
          ? set('available', { version: result.version, notes: result.notes })
          : set(result.status);
      } catch (problem) {
        return failed(problem);
      }
    },
    async install() {
      if (state.status !== 'available') return state;
      const { version } = state;
      set('downloading', { version });
      try {
        const download = await updater.download(version);
        set('installing', { version });
        await startInstaller(download);
        return state;
      } catch (problem) {
        return failed(problem);
      }
    },
    dismiss() {
      return state.status === 'available' ? set('deferred') : state;
    },
  };
}

module.exports = { createUpdateUi };
