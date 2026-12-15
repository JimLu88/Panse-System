// Browser-extension session only. Pass the already logged-in history tab, never an IM client.
// Use with the documented browser tab interface. No node modules, network or customer sends.
function shiftFor(day) {
  return new Date(day+'T00:00:00Z').getUTCDay()===6 ? 'tb697331180593' : '鹭鸶'
}
async function queryDay(tab, staff, day) {
  if (staff!==shiftFor(day)) throw Error("请按聊天当天的排班查询")
  const page = await tab.getAXState({emit:false,disableDiffing:true})
  if (!page.includes("畔色木作") || !page.includes("tb697331180593") || !page.includes("聊天记录查询")
      || !page.includes("myseller.taobao.com/home.htm/app-customer-service/toolpage/Message")
      || !/^\d{4}-\d{2}-\d{2}$/.test(day) || !staff) throw Error("查询页或日期不符")
  const f = tab.playwright.frameLocator('iframe[src*="market.m.taobao.com/app/qn/im-history-search/"]')
  const inputs = f.locator('input')
  const values = () => inputs.evaluateAll(es=>es.map(e=>e.value))
  const state = () => tab.getAXState({emit:false,disableDiffing:true})
  if ((await values()).length!==4) throw Error('查询表单已改变')
  if ((await values())[0]) await inputs.nth(0).fill('')
  if ((await values())[1]!==staff) await inputs.nth(1).fill(staff)
  await state()
  await f.getByPlaceholder('起始日期').click({timeout:5000})
  await state()
  const cell=f.locator('td[title="'+day+'"]')
  for(let i=0;i<2;i++) {
    if (await cell.count()!==1) throw Error("日历需检查目标月份")
    await cell.click({timeout:4000})
    await state()
  }
  await f.getByText('确定',{exact:true}).click({timeout:5000})
  await state()
  if (JSON.stringify(await values())!==JSON.stringify(['',staff,day,day])) throw Error("日期或员工不符")
  await f.getByRole('button',{name:'查询',exact:true}).click({timeout:5000})
  await state()
}

async function historyReader(tab, staff, day) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || !staff) throw Error('需要员工与自然日')
  const archive=[]
  if (staff!==shiftFor(day)) throw Error("排班不符")
  const check = (ok, reason) => { if (!ok) throw Error(reason) }
  const state = () => tab.getAXState({emit:false,disableDiffing:true})
  const pw = tab.playwright
  const selector = 'iframe[src*="market.m.taobao.com/app/qn/im-history-search/"]'
  const f = pw.frameLocator(selector)
  const left = f.locator('.message-list-left'), right = f.locator('.message-list-right')
  const names = () => left.locator('.results-list').allTextContents({timeout:5000})
  const checkPage = async () => {
    const s = await state()
    check(s.includes('畔色木作') && s.includes('tb697331180593') && s.includes('聊天记录查询')
      && s.includes('myseller.taobao.com/home.htm/app-customer-service/toolpage/Message'), '核对历史页、店铺与登录')
    const inputs = await f.locator('input').evaluateAll(els => els.map(e => e.value))
    check(inputs.length===4 && !inputs[0] && inputs[1]===staff && inputs[2]===day && inputs[3]===day,
          '请先用员工及同一日的两个日期查询，客户昵称留空')
  }
  await checkPage()
  const list = await names()
  check(list.length && new Set(list).size===list.length,'名单为空或重名，不能自动判定无待办')
  const shots = [], covered = new Set(), rows = [], results = [], orderHints = []
  const measure = async loc => {
    const frame = await pw.locator(selector).evaluate(el => {
      const r=el.getBoundingClientRect()
      return [r.left,r.top,innerWidth,innerHeight]
    })
    const [x,y,width,height,scroll,full] = await loc.evaluate(el=>{
      const r=el.getBoundingClientRect()
      return [r.x,r.y,r.width,r.height,el.scrollTop,el.scrollHeight]
    })
    const l=Math.ceil(frame[0]+x), t=Math.ceil(frame[1]+y)
    const w=Math.floor(Math.min(width,frame[2]-l)), h=Math.floor(Math.min(height,frame[3]-t))
    check(l>=0 && t>=0 && w>=140 && h>=140,'历史页可见区域不足')
    return {clip:{x:l,y:t,width:w,height:h},point:[l+Math.floor(w/2),t+Math.floor(h/2)],scroll,full,height}
  }
  const stable = async loc => {
    let last
    for (let i=0;i<8;i++){
      const cur=await measure(loc)
      if (JSON.stringify(cur)===JSON.stringify(last)) return cur
      last=cur
    }
    throw Error('列表仍在变化')
  }
  let pos = await stable(left)
  if (pos.scroll>0) {
    await tab.scroll(pos.point,'up',Math.ceil(pos.full/pos.height)+2)
    await state()
    pos=await stable(left)
  }
  check(pos.scroll===0,'未到名单开头')
  for(let j=0;j<150;j++){
    const indices=await left.evaluate((el,h)=>{
      const t=el.getBoundingClientRect().top
      return Array.from(el.querySelectorAll('.results-list'),(r,i)=>{
        const b=r.getBoundingClientRect()
        return b.top>=t && b.bottom<=t+h ? i : -1
      }).filter(i=>i>=0)
    },pos.clip.height)
    shots.push(await tab.screenshot({clip:pos.clip}))
    indices.forEach(i=>covered.add(i))
    if(pos.scroll+pos.height>=pos.full-2) break
    await tab.scroll(pos.point,'down',Math.min(.65, pos.clip.height/(pos.clip.y+pos.clip.height)*.75))
    await state()
    pos=await stable(left)
  }
  check(list.length===covered.size && JSON.stringify(await names())===JSON.stringify(list),'名单截图未完全覆盖')
  const read = () => right.evaluate(el=>{
    let date=''
    const lines=[]
    for (const n of el.querySelectorAll('[class*="_groupTime_"],[class*="_chatWrap_"]')){
      if(n.className.includes('_groupTime_')) {date=n.innerText.trim();continue}
      const s=n.innerText.trim().split('\n')
      const at=s.shift(), author=s.pop()
      lines.push({date,at,author,text:s.join(' '),image:!!n.querySelector('img')})
    }
    return {lines,end:el.innerText.trim().endsWith('没有更多内容了'),empty:el.innerText.trim()==='没有搜索到查询的聊天消息'}
  })
  async function readOne(index) {
    await checkPage()
    const name=list[index]
    check(name && JSON.stringify(await names())===JSON.stringify(list),'名单变化')
    await left.getByText(name,{exact:true}).click({timeout:5000})
    await state()
    let previous=[]
    for(let p=0;p<40;p++){
      let data=await read()
      for(let retry=0;retry<5&&(data.lines.length<=previous.length ||
          data.lines.some(x=>x.author!==name && x.author!=='tb697331180593' && !x.author?.startsWith('tb697331180593:') && x.author!=='服务助手'));retry++){
        await state()
        data=await read()
      }
      check(await left.locator('.results-list-active').innerText({timeout:3000})===name,'切换客户失败')
      check(data.lines.length>previous.length && JSON.stringify(data.lines.slice(0,previous.length))===JSON.stringify(previous),
            '聊天空白或翻页不连续，保留缺口')
      check(data.lines.every(x=>x.author===name || x.author==='tb697331180593' || x.author?.startsWith('tb697331180593:') || x.author==='服务助手'),
            '发言人需要核对')
      if(data.end) {
        const dayLines=data.lines.filter(x=>x.date===day)
        check(dayLines.length && dayLines.every(x=>/^\d\d:\d\d:\d\d$/.test(x.at)),'日期或时间不明')
        archive[index]=dayLines
        rows[index]={name,end:true,total:dayLines.length,unknown:dayLines.filter(x=>x.text.includes('请在客户端查看')).length,
          image:dayLines.filter(x=>x.image&&!x.text).length}
        // Only a labelled order reference is a candidate. Never use a nickname or an unlabeled number.
        orderHints[index]=[...new Set(dayLines.flatMap(x=>Array.from(
          x.text.matchAll(/(?:订单号|订单编号|主订单号)\s*[:：]?\s*(\d{16,22})(?!\d)/g),m=>m[1])))]
        results[index]=dayLines.map(x=>[x.at,x.author===name?'客户':x.author==='服务助手'?'助手':'客服',
          x.text.replaceAll(name,'[客户]').replace(/(?:收件人|收货地址|联系电话|收货人|手机号码|联系地址)\s*[:：]?.*/g,'[个人信息]').replace(/https?:\/\/\S+/g,'[链接]').replace(/\d{7,}/g,'[号码]').slice(0,400)||'[图]'])
        return rows[index].total
      }
      previous=data.lines
      const m=await stable(right)
      await tab.scroll(m.point,'down',Math.ceil(m.full/m.height)+2)
      await state()
    }
    throw Error('超过单会话翻页上限')
  }
  function roster(){
    check(rows.filter(Boolean).length===list.length,'尚未翻完全部客户')
    const chars='ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'
    function encode(a){
      let result=''
      for(let i=0;i<a.length;i+=3){
        const x=a[i]*65536+(a[i+1]||0)*256+(a[i+2]||0)
        result+=chars[x>>18]+chars[(x>>12)&63]+(i+1<a.length?chars[(x>>6)&63]:'=')+(i+2<a.length?chars[x&63]:'=')
      }
      return result
    }
    return JSON.stringify({staff,day,rows,archive,shots:shots.map(encode)})
  }
  return {count:list.length,readOne,results,orderHints,roster}
}
