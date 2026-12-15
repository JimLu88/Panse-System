const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const { test } = require('node:test');

function load(file) {
  const src = fs.readFileSync(path.join(__dirname, '../src', file), 'utf8');
  const { outputText } = ts.transpileModule(src, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 }
  });
  const result = {};
  new Function('exports', outputText)(result);
  return result;
}
const { foldedMessage } = load('pages/customerHistoryDisplay.ts');
const { customerServiceTabs, filterMenuByPerms, PERM_TREE, resolvePagePerm, canAccessPerm } = load('auth/permissions.ts');
const todo = 'customer-followup', history = 'customer-history';
const unavailable = '请在客户端查看原始聊天记录，网页版无法展示';

test('普通文字、简短回应、固定话术、含卡片字样的要求不折叠', () => {
  for (const text of ['好的','谢谢','OK','收到！','欢迎光临畔色木作','https://example.com','[图片] 做成 680 毫米',
    '【卡片】请替我改地址','我需要一张卡片','客户说 ' + unavailable,'[链接]','已读']) {
    assert.equal(foldedMessage(text), null);
  }
});
test('整条为卡片、纯媒体或不可读消息才可折叠', () => {
  for (const text of ['[图片]', '【商品卡片】', '［订单卡片］', '[无文字]', '', '  ', unavailable, '[视频]']) {
    assert.ok(foldedMessage(text));
  }
});
test('财务之后独立客服，旧链接继续用原权限', () => {
  assert.equal(PERM_TREE[PERM_TREE.findIndex(x=>x.key==='g-finance')+1].key,'g-service');
  for (const key of [todo, history]) {
    assert.deepEqual(PERM_TREE.filter(g => g.children.some(c => c.key === key)).map(g=>g.key), ['g-service']);
    assert.equal(resolvePagePerm('/' + key, ''), key);
  }
});
for (const [role, perms, expected] of [
  ['admin', null, [todo,history]], ['operator', null, [todo]],
  ['operator',[todo],[todo]], ['viewer',[history],[history]],
  ['operator',[history,todo],[todo,history]], ['viewer',['orders'],[]], ['viewer',[],[]],
]) {
  test('菜单与两页访问权限一致 ' + role + '/' + JSON.stringify(perms), () => {
    const user = { role, page_perms: perms };
    const tabs = customerServiceTabs(user).map(t => t.key);
    assert.deepEqual(tabs,expected);
    if (tabs.length) {
      const menu = filterMenuByPerms([{key:'g-service',children:[{key:tabs[0]}]}],user);
      assert.equal(menu[0].children[0].key,expected[0]);
    }
    for (const page of [todo,history]) {
      assert.equal(canAccessPerm(user,resolvePagePerm('/'+page,'')),expected.includes(page));
    }
  });
}
