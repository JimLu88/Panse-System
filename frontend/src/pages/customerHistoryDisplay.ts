// 旧档案的 label 也标记了问候、链接等可读文字。只有整条都是占位符才折叠。
export function foldedMessage(text: string): string | null {
  const value = text.trim();
  if (!value) return '无文字记录';
  if (/^请在客户端查看原始聊天记录[，,]网页版无法展示[。.]?$/.test(value)) return '仅千牛客户端可查看';
  const marker = value.match(/^(?:\[([^\]]+)\]|【([^】]+)】|［([^］]+)］)$/);
  if (!marker) return null;
  const kind = marker[1] || marker[2] || marker[3];
  if (/^(?:卡片|(?:商品|宝贝|订单|物流|服务|退款|优惠券|店铺|链接)卡片?)$/.test(kind)) return kind;
  if (/^(?:图片|视频|语音|文件|无文字|无法显示|消息无法展示|不支持的消息类型)$/.test(kind)) return kind;
  return null;
}
