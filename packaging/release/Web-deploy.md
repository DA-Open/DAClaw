# DaraOS personal Web package

Extract the ZIP into a versioned directory. The React app is contained in `web-dist/`, including its fonts, images, and JavaScript. Serving these files requires neither Node.js nor a public domain. Deploy the files at the site root and route SPA paths to `index.html`. Requests for missing assets and API paths need their own responses.

The app calls `/api/harness` on the same origin. It needs a separately configured Harness API, including its normal account authentication. The ZIP includes no login credentials, API process, Worker, PostgreSQL, or installer update source. Deploy with an existing static web server and API service on the offline lab network, or use loopback for a single machine. Staff can open the site by its LAN IP when the site's trusted TLS certificate covers that IP.

## Nginx

`nginx-personal.conf` is a configuration for a separate site. Its document root is `/usr/share/nginx/html` and its default HTTP listener is 8080. Copy or mount `web-dist/` at that root. For a non-container server set the root to the deployed path. `/assets/dara-release.json` describes this static Web build and remains readable at loopback when the API is down.

The API target defaults to `http://127.0.0.1:8090/`. For an Nginx container, loopback refers to that container. Set `proxy_pass` under `location /api/harness/` to the intended internal API IP and port. Keep the trailing slash so Nginx strips that prefix. Bring your own controlled Harness accounts. The site allows HTTP on loopback for local testing and rejects non-loopback HTTP. Terminate TLS at the site for lab network access, using the existing TLS include and a lab-trusted certificate covering the IP or internal hostname. This also protects login and model settings. The inherited device route restrictions continue to apply. A separate site leaves existing legacy services in place.

Check the configuration, switch the Web root to the new version, and reload the selected server. Verify the root, a SPA deep link, `/assets/dara-release.json`, and actual login to the configured API. A browser cannot acquire local desktop privileges from this package. If the API is unavailable, check the static page separately from the connection error.

The personal Web site forwards only the listed HTTP methods and paths. The original desktop bridge handles native device and local-file operations. For a standalone loopback Nginx site, the TLS include glob may have zero matches. For TLS on a managed site, place the site's listener and certificate settings in that include directory.

## Local login before deployment

With an isolated Harness API running on loopback, a build machine can also preview the extracted production assets through the source's existing Vite proxy. Run this from `build-work/source/web/` in the build output, or from `web/` in the corresponding checkout after `npm ci`. Enter a token issued by that API and check that an authorized test project appears.

```powershell
$env:DARA_HARNESS_API_TARGET = 'http://127.0.0.1:58090'
npm run preview -- --host 127.0.0.1 --port 55187 --strictPort --outDir '<absolute path to extracted web-dist>'
```

Use the actual isolated API port and a free preview port. The example uses a separate port from the existing development app. When the preview is closed, no static site is deployed. An offline lab serving the ZIP directly needs only the static server and the API described above.

## Stage and roll back a lab site

Check the ZIP's SHA-256 against trusted `release-artifacts.json` and its extracted files against `web-assets.json`. An operator at the build checkout can stage into a dedicated directory and generate its Nginx configuration. This optional tool runs offline with Node.js. The site only needs Nginx and the separately configured API.

```sh
node packaging/release/publish-web.cjs publish <extracted-web-or-build-directory> <empty-site-directory> <nginx-mount-path>
node packaging/release/publish-web.cjs rollback <site-directory>
```

The helper verifies the static asset hashes before activating a version. It keeps the previous release and atomically selects a version in `current-nginx.conf`; restarting or reloading a server is the operator's separate action. Instead of staging afterwards, pass `-WebPublishDirectory` to the build script, and use `-WebServingDirectory` if Nginx sees the folder under a different mount path.

`api_compat` identifies the expected Harness API family. `pg_schema` identifies the source's migration head. Check that the restored Web release is compatible with the running API before reloading Nginx. The static site does not alter the database. Desktop installer and signed update-feed distribution are separate operations.

## API surface review before packaging

Both builds run `python -I packaging/release/check_surfaces.py` against the archived revision (Python 3.10+ standard library). For a new or removed route, update `api-surfaces.txt` with the intended audience. Check the proxy allowlist, workspace entry point, unavailable-state behavior, and a browser test for user-facing changes. Keep device calls and operator controls scoped to their own clients.

The check compares decorated routes by module, method and path expression and checks workspace references for advertised feature flags. It cannot verify the resolved value of a path constant, runtime permissions or button behavior. Exercise the relevant flow against an isolated API before rollout.
