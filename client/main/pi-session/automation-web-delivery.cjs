'use strict';

const { MARKER, lastAssistantText } = require('./output-continuation');

// Inspect only the saved business instruction. The dispatch envelope itself
// explains webpage delivery even when the plan asks for ordinary text.
function returnedSource(request, accumulator, firstMessage) {
  const marker = '【已保存的工作说明】';
  const at = request.indexOf(marker);
  const instruction = at < 0 ? request : request.slice(at + marker.length);
  const deliverPage = /(?:返回|输出|交付|生成|制作|保存|导出)[^。！？\n]{0,30}(?:html\b|网页)|(?:html\b|网页)[^。！？\n]{0,24}(?:返回|输出|交付|导出)|(?:return|deliver|export|generate|save)\b[^.!?\n]{0,40}\b(?:html|web\s?page)\b/i;
  const { positive, excluded } = require('../conversation/delivery-selection').formatExclusions(instruction);
  if (excluded.has('html') || !deliverPage.test(positive) ||
      /源码|源代码|代码块|示例代码|(?:不|禁止)(?:要|能|允许)?(?:生成|写入|写|创建|保存)\s*(?:任何)?文件|(?:只|仅)(?:需|要)?(?:贴|返回|回复|输出|展示)(?:文本|代码)|source code|code (?:sample|block)|do not (?:write|create) files/i.test(instruction)) return false;
  const answer = lastAssistantText(accumulator, firstMessage);
  const start = answer.search(/^[ \t]*(?:<!doctype\s+html\b[^>]*>\s*)?<html\b/im);
  return start >= 0 && /<\/html\s*>/i.test(answer.slice(start)) &&
    !/\]\([^\n)]*\.html?(?:#[^\n)]*)?\)/i.test(answer);
}

async function hasDeliveredPage(ctx, from) {
  const { files } = await ctx.handle.outputSnapshotAsync();
  const { linked } = require('../conversation/delivery-contract').replyReferences(ctx.outputRoot,
    lastAssistantText(ctx.acc, from), files);
  return files.some(file => /\.html?$/i.test(file.relative) && file.size > 0 &&
    (file.changedInTurn || linked.has(file.path)));
}

const correction = [MARKER,
  '请使用当前会话已授权的文件工具，把刚才生成的完整 HTML 保存到本轮交付目录，核验后返回该网页的相对路径链接。复用已有查询结果，不要重新查询、创建计划或重复执行其他操作。如果无法生成文件，请说明原因。',
  '</soduwork-internal-output-continue>'].join('\n');

module.exports = { returnedSource, hasDeliveredPage, correction };
