'use strict';

const http = require('node:http');
const path = require('node:path');
const { loopbackOrigin } = require('./contract.cjs');

const titles = new Map([
  ['dataset', '选择评测数据文件夹'],
  ['output', '选择评测结果保存文件夹'],
  ['download', '选择评测数据下载文件夹'],
]);
const maxReceiptBytes = 4096;

function evaluationFolderTitle(purpose) {
  return titles.get(purpose);
}

function folderReceipt(chunks) {
  const value = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(chunks)));
  if (!value || typeof value !== 'object' || Object.keys(value).length !== 2
      || typeof value.ref !== 'string' || !/^dir_[0-9a-f]{32}$/.test(value.ref)
      || typeof value.label !== 'string' || !value.label.trim() || value.label.length > 255
      || value.label === '.' || value.label === '..' || /^[A-Za-z]:/.test(value.label)
      || /[\\/\x00-\x1f\x7f]/.test(value.label)) throw new Error();
  return { ref: value.ref, label: value.label };
}

async function registerEvaluationFolder(origin, token, purpose, selectedPath, timeoutMs = 5000) {
  try {
    if (!loopbackOrigin(origin) || typeof token !== 'string' || !/^[0-9a-f]{64}$/.test(token)
        || !evaluationFolderTitle(purpose) || typeof selectedPath !== 'string' || !path.isAbsolute(selectedPath)
        || selectedPath.includes('\0')) throw new Error();

    const payload = Buffer.from(JSON.stringify({ purpose, path: selectedPath }));
    return await new Promise((resolve, reject) => {
      const rejectRequest = () => reject(new Error());
      const request = http.request(origin + '/_dara/evaluation-folder', {
        method: 'POST',
        agent: false,
        signal: AbortSignal.timeout(timeoutMs),
        headers: {
          Origin: origin,
          Authorization: 'Bearer ' + token,
          'Content-Type': 'application/json',
          'Content-Length': payload.length,
        },
      }, (response) => {
        response.on('error', rejectRequest);
        if (response.statusCode !== 200 || !/^application\/json(?:\s*;|$)/i.test(response.headers['content-type'] ?? '')) {
          response.destroy();
          rejectRequest();
          return;
        }
        const chunks = [];
        let size = 0;
        response.on('data', (chunk) => {
          size += chunk.length;
          if (size <= maxReceiptBytes) chunks.push(chunk);
          else {
            response.destroy();
            rejectRequest();
          }
        });
        response.on('end', () => {
          try {
            resolve(folderReceipt(chunks));
          } catch {
            rejectRequest();
          }
        });
      });
      request.on('error', rejectRequest);
      request.end(payload);
    });
  } catch {
    throw new Error('无法选择评测目录。');
  }
}

module.exports = { evaluationFolderTitle, registerEvaluationFolder };
