// Upstream uses dynamic imports with absolute drive paths for simulator cases.
import { registerHooks } from 'node:module';
import { pathToFileURL } from 'node:url';
registerHooks({
  resolve(specifier, context, next) {
    return next(/^[a-z]:[\\/]/i.test(specifier) ? pathToFileURL(specifier).href : specifier, context);
  }
});
