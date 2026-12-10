import { execFile } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { join } from 'node:path';
const probe = await readFile(new URL('./masta-probe.ps1', import.meta.url), 'utf8');
const probeCommand = Buffer.from(probe, 'utf16le').toString('base64');
const probeTimeoutMs = 150000;

export function isMastaTask(text) {
  return /\bMASTA\b|\.masta(?:results)?\b|建模|(?:生成|创建|建立|构建|新建|修改|保存|导出|续建).{0,18}模型|求解|仿真|复算|重算|跑算例|复载|花键|\bsplines?\b/i.test(text);
}

export async function runMastaPowerShell(commandText, { signal, timeout = probeTimeoutMs, environment = {} } = {}) {
  signal?.throwIfAborted();
  const system = join(process.env.WINDIR ?? 'C:\\Windows', 'System32');
  const powershell = join(system, 'WindowsPowerShell', 'v1.0', 'powershell.exe');
  const stdout = await new Promise((resolve, reject) => {
    // The MASTA runtime can hang when PowerShell is launched directly by Node.
    // Only the application supplies commandText. Job data travels through a file.
    const command = `""${powershell}" -NoProfile -NonInteractive ${commandText}"`;
    let interrupted;
    const worker = execFile(join(system, 'cmd.exe'), ['/d', '/s', '/c', command], {
      windowsHide: true, windowsVerbatimArguments: true, maxBuffer: 128 * 1024,
      env: { ...process.env, ...environment },
    }, (error, output) => {
      clearTimeout(timer);
      signal?.removeEventListener('abort', onAbort);
      if (interrupted) reject(interrupted);
      else if (error) reject(error);
      else resolve(output);
    });
    const stop = reason => {
      if (interrupted) return;
      interrupted = reason;
      if (!worker.pid || worker.exitCode !== null) return;
      execFile(join(system, 'taskkill.exe'), ['/pid', String(worker.pid), '/t', '/f'], { windowsHide: true }, error => {
        if (error) worker.kill();
      });
    };
    const onAbort = () => stop(new Error('aborted'));
    const timer = setTimeout(() => stop(new Error('mastaTimeout')), timeout);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
  const statusLine = stdout.split(/\r?\n/).reverse().find(line => line.trim().startsWith('{'));
  return JSON.parse(statusLine);
}

export async function checkMasta(signal) {
  try {
    return await runMastaPowerShell('-EncodedCommand ' + probeCommand, { signal });
  } catch (error) {
    if (error.message === 'mastaTimeout' && !signal?.aborted) return { state: 'initTimeout' };
    return { state: 'unknown' };
  }
}

export function mastaNotice(result) {
  const component = result.component ? '（' + result.component + '）' : '';
  switch (result.state) {
    case 'smartAppControlOn':
      return 'Windows 拦截了 MASTA 组件' + component + '，本机已启用智能应用控制。' +
        '请向 SMT 获取与当前许可证兼容、组件签名有效的版本，修复 MASTA 后回到原对话重试。本轮可继续整理资料和建模草案。';
    case 'policyBlocked':
      return 'Windows 应用控制策略阻止 MASTA 加载组件' + component +
        '。请设备管理员核对代码完整性事件 3077，确认生效策略和安装包签名。修复后可在原对话继续建模。';
    case 'notDetected':
      return '环境检查未找到已注册的 MASTA 安装。如果使用自定义安装位置，可以在对话中提供路径。';
    case 'apiMissing':
      return '已检测到 MASTA ' + result.version + '，安装目录中缺少与该版本匹配的 API。可先继续整理资料和建模草案。';
    case 'initFailed':
      return 'MASTA API 初始化未通过' + component + '。建模前需要确认组件和运行环境。';
    case 'initTimeout':
      return '本次 MASTA 环境检查等待了 ' + probeTimeoutMs / 1000 + ' 秒，初始化未返回。许可证尚未检查。';
    default:
      return '';
  }
}
