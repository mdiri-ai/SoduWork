'use strict';

// The Electron preflight, single-instance lock and credential recovery must
// remain available before the desktop can start. Runtime IPC already needs
// the registry during that phase, so it lives alongside the desktop plugin.
function createDesktopHost() {
  const { Context } = require('@cordisjs/core');
  const context = new Context();
  let mounted = false, closing;
  return {
    context,
    mount(start) {
      if (closing) throw Error('Desktop host is closing');
      if (mounted) return false;
      const registry = context.soduWorkAgentRuntime;
      if (!registry) throw Error('Desktop needs an Agent runtime');
      mounted = true;
      // Electron installs the handlers synchronously. Propagate setup errors
      // to the caller instead of leaving a failed plugin behind a blank window.
      let started = false, failure;
      const scope = context.plugin({
        name: 'soduwork-desktop',
        inject: ['soduWorkAgentRuntime'],
        apply(ctx) {
          try {
            const cleanup = start(ctx);
            if (typeof cleanup === 'function') ctx.on('dispose', cleanup);
            started = true;
          } catch (error) { failure = error; }
        },
      });
      if (!started) {
        scope.dispose();
        throw failure || Error('Desktop plugin failed to start');
      }
      void context.start().catch(error => console.error('[desktop] Cordis startup failed', error));
      return true;
    },
    close(disposeRuntime) {
      // The bridge drains live sessions before the registry and its children
      // disappear. A cancelled before-quit must not tear down the application.
      return closing ||= Promise.resolve().then(disposeRuntime).finally(() => context.stop());
    },
  };
}

let desktop;
module.exports = { createDesktopHost, get desktop() { return desktop ||= createDesktopHost(); } };
