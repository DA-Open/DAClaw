'use strict';

const stateText = {
  configured: '待检查',
  unconfigured: '更新源未配置',
  config: '更新配置无效',
  checking: '正在检查更新',
  current: '已是当前版本',
  available: '有可用更新',
  downloading: '正在下载、核验更新',
  installing: '正在退出并交给安装器',
  network: '无法访问更新服务',
  signature: '更新签名无效',
  manifest: '更新清单无效',
  expired: '更新清单已过期或与本机时钟不符',
  incompatible: '更新与当前系统或数据库版本不兼容',
  rollback: '已拒绝较旧版本或重复使用的版本号',
  integrity: '安装包长度或摘要不符',
  staging: '无法准备专用下载目录',
  download: '无法保存安装包',
  handoff: '无法将系统交给安装程序',
};

function updateStateLabel(state, version) {
  return '版本 ' + version + ' · ' + (stateText[state] ?? stateText.handoff);
}

function createUpdateUi({ updater, confirm, startInstaller, onState }) {
  let pending;

  async function attempt(manual) {
    let approved = false;
    try {
      onState('checking');
      const result = await updater.check();
      onState(result.status, result.version);
      if (result.status !== 'available') {
        if (manual) {
          await confirm({
            type: result.status === 'config' ? 'warning' : 'info',
            title: 'DaraOS 更新检查',
            message: updateStateLabel(result.status, result.currentVersion),
            buttons: ['关闭'],
          });
        }
        return false;
      }
      const choice = await confirm({
        type: 'info',
        title: 'DaraOS 更新',
        message: '发现新版本 ' + result.version,
        detail: '当前版本 ' + result.currentVersion
          + '。确认后下载并核验安装包，然后退出 DaraOS。安装界面将单独打开。'
          + (result.notes ? '\n\n' + result.notes : ''),
        buttons: ['暂不更新', '安装并退出'],
      });
      if (choice !== 1) return false;
      approved = true;
      onState('downloading', result.version);
      const packageFile = await updater.download(result.version);
      onState('installing', result.version);
      await startInstaller(packageFile);
      return false;
    } catch (problem) {
      const state = Object.hasOwn(stateText, problem?.code) ? problem.code : 'handoff';
      onState(state);
      if (!manual && !approved) return false;
      return (await confirm({
        type: 'warning',
        title: 'DaraOS 更新未完成',
        message: stateText[state],
        detail: '当前版本仍可使用。你可以重试更新检查。',
        buttons: ['关闭', '重试'],
      })) === 1;
    }
  }

  return {
    check(manual) {
      if (!pending) {
        pending = (async () => {
          let retry = await attempt(manual);
          while (retry) retry = await attempt(true);
        })().finally(() => { pending = undefined; });
      }
      return pending;
    },
  };
}

module.exports = { createUpdateUi, updateStateLabel };
