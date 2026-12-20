import { spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const root = new URL('../', import.meta.url);
const web = new URL('apps/web/', root);
const vitestShim = new URL('node_modules/.bin/vitest', web);
const windowsShim = new URL('node_modules/.bin/vitest.cmd', web);
const testArgs = process.argv.slice(2);

// A WSL install has a shell shim but its native modules cannot run in Windows.
const useWsl = process.platform === 'win32' && existsSync(vitestShim) && !existsSync(windowsShim);
const result = useWsl
  ? spawnSync('wsl.exe', [
      '--cd', fileURLToPath(root), '--exec', 'bash', '-lc',
      `nvm_script="\${NVM_DIR:-$HOME/.nvm}/nvm.sh"
if [ -s "$nvm_script" ]; then
  . "$nvm_script" --no-use && nvm use --silent || exit
fi
exec env COREPACK_ENABLE_NETWORK=0 corepack pnpm --filter @money-machine/web test "$@"`,
      'run-web-tests', ...testArgs,
    ], { stdio: 'inherit' })
  : spawnSync(process.execPath, ['node_modules/vitest/vitest.mjs', 'run', ...testArgs], {
      cwd: web,
      stdio: 'inherit',
    });

if (result.error) {
  console.error(result.error.message);
}
process.exitCode = result.status ?? 1;
