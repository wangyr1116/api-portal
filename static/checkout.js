// Merchant view and operator settings use separate endpoints.
(()=>{
  const $=id=>document.getElementById(id);
  const shop=$('shop'), work=document.querySelector('main'), lab=$('lab');
  let nextKey=crypto.randomUUID(), active=null, rows=[], busy=false;
  const money=n=>'¥'+(n/100).toFixed(2);
  const states={new:'待付款',paid:'付款成功',timeout:'付款待确认',rejected:'付款未成功',pending:'退款处理中',processing:'退款处理中',unknown:'退款待确认',failed:'退款失败',succeeded:'退款成功'};
  async function request(path,body){
    const res=await fetch('/lab/'+path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});
    const data=await res.json();
    if(!res.ok)throw Error(typeof data.detail==='string'?data.detail:'请核对订单信息');
    return data;
  }
  function tabs(orders,id=currentId){
    window.openOrders=orders;
    history.replaceState(null,'',orders?'/report?view=orders':'/report'+(id?'?ticket='+encodeURIComponent(id):''));
    work.hidden=orders;shop.hidden=!orders;
    $('ordersTab').setAttribute('aria-pressed',orders);
    $('ticketsTab').setAttribute('aria-pressed',!orders);
  }
  async function openTicket(id){
    tabs(false,id);
    if(id) await showDetail(id);
    else await loadTickets();
    window.scrollTo(0,0);
  }
  const panel=$('refundPanel');
  let watching='',timer,cycle=0;
  function startProgress(amount){
    clearTimeout(timer);cycle++;watching='';
    $('refundTotal').textContent=money(amount);
    $('refundRef').textContent='正在提交原路退款…';
    $('steps').innerHTML='';
    $('progressNote').textContent='正在核对可退金额，请勿重复提交。';
    $('progressActions').innerHTML='';
    if(!panel.open)panel.showModal();
  }
  function display(d){
    const sent=d.events.find(e=>e.direction==='submit'),cb=d.events.find(e=>e.direction==='webhook');
    const done=d.status==='succeeded', failed=d.status==='failed', bad=d.attention&&!d.scheduled;
    const timeout=sent?.http_status===504, accepted=sent?.http_status===202;
    const clock=t=>t?t.slice(11,19):'';
    const line=(label,detail,state,time)=>`<li class="${state}"><i aria-hidden="true">${{ok:'✓',warn:'!',now:'•',later:''}[state]}</i><div><b>${label}</b><time>${clock(time)}</time><small>${detail}</small></div></li>`;
    $('steps').innerHTML=[
      line('退款申请已提交','退款单已写入数据库，同一笔交易已预留 '+money(d.amount_minor)+' 退款额度。','ok',d.created_at),
      line(sent?'后台任务已执行':bad&&d.job==='pending'?'等待 Worker 领取':bad?'后台任务未完成':'等待后台领取任务',
        !d.job?'暂未查到任务记录。':sent?'Worker 已领取 Outbox 任务，向支付渠道发起退款。':d.job==='pending'?'Outbox 任务已写入，尚未向渠道提交。':'Outbox 任务正在处理。',
        sent?'ok':bad?'warn':'now',sent?.created_at),
      line(timeout?'渠道响应超时':accepted?'支付渠道已受理':sent?'渠道返回结果':'等待渠道受理',
        timeout?'HTTP 504 · 未及时收到响应，渠道可能已受理。':accepted?'HTTP 202 · 渠道已接收申请，等待最终结果。':sent?'请核对渠道记录。':'收到渠道响应后更新。',timeout?'warn':accepted?'ok':sent?'warn':'later',sent?.created_at),
      line(done?'退款成功':failed?'退款失败':bad&&accepted?'结果通知延迟':'等待退款结果',
        done?(cb?'已收到渠道通知，退款金额已结算。':d.events.some(e=>e.direction==='query')?'主动查单确认退款成功，退款金额已结算。':'已核实退款结果。'):failed?'请查看退款记录。':bad&&accepted?'尚未收到渠道的最终通知，退款仍在处理中。':'以渠道最终结果为准。',done?'ok':failed||bad&&accepted?'warn':accepted?'now':'later',cb?.created_at)
    ].join('');
    const note=$('progressNote');
    note.className=bad||failed?'alert':'';
    note.textContent=d.ticket_id?'已提交技术支持，可在工单中补充信息、查看回复。':done?'本笔退款已完成，可在订单中查看退款记录。':failed?'本笔退款未成功，请核对订单。':bad?
      (timeout?'渠道响应超时。':accepted?'渠道通知延迟。':d.job==='pending'?'退款任务仍在排队。':'后台处理异常。')+'请勿重复退款。创建工单将附上订单号、退款号和处理记录。':
      '后台正在处理，关闭窗口后仍可从退款记录查看进度。';
    if(d.scheduled&&!d.ticket_id)note.textContent='退款已排入计划，执行时间还没到。到期后系统会自动提交。';
    $('progressActions').innerHTML=d.ticket_id?'<button id="goSupport">查看工单</button>':d.attention?'<button id="sendSupport">创建工单</button>':done||failed?'<button id="finishProgress">完成</button>':'';
    if(d.ticket_id)$('goSupport').onclick=()=>{panel.close();openTicket(d.ticket_id)};
    if($('finishProgress'))$('finishProgress').onclick=()=>panel.close();
    if($('sendSupport'))$('sendSupport').onclick=async e=>{
      const seq=cycle;
      e.target.disabled=true;
      try{
        const t=await request('refunds/'+encodeURIComponent(watching)+'/escalate',{});
        if(seq===cycle)display({...d,ticket_id:t.ticket_id});
        await refresh();
      }catch(err){if(seq===cycle)retryProgress(err.message)}
    };
    return done||failed||d.attention;
  }
  function retryProgress(message){
    $('progressNote').textContent=message+'，请刷新进度，勿重复退款。';
    $('progressActions').innerHTML='<button id="again">刷新进度</button>';
    $('again').onclick=()=>watch(watching);
  }
  async function watch(id){
    if(!panel.open)return;
    watching=id;
    const seq=++cycle;
    $('refundRef').textContent='退款号 '+id;
    try{
      const data=await request('refunds/'+encodeURIComponent(id)+'/progress');
      if(seq!==cycle)return;
      if(display(data))await refresh();
      else timer=setTimeout(()=>watch(id),450);
    }catch(err){if(seq===cycle)retryProgress(err.message)}
  }
  panel.onclose=()=>{cycle++;clearTimeout(timer);run(async()=>{})};
  function refundLine(r){
    return `<div class="paymentRow"><div class="statusline"><b>${money(r.amount_minor)} · ${r.attention?'退款进度待核实':states[r.status]}</b>
      <button class="secondary" data-progress="${esc(r.refund_id)}" data-amount="${r.amount_minor}">查看进度</button>
      ${r.ticket_id?'<button class="secondary" data-ticket="'+esc(r.ticket_id)+'">查看工单</button>':''}</div>
      <small>退款号 ${esc(r.refund_id)}</small></div>`;
  }
  function draw(){
    const paid=rows.filter(o=>o.state==='paid');
    const sum=f=>money(paid.reduce((a,b)=>a+(b[f]||0),0));
    $('totals').innerHTML=[['订单数',rows.length],['已收款',sum('amount')],['退款处理中',sum('reserved')],['已退款',sum('settled')]].map(([k,v])=>'<div>'+k+'<b>'+v+'</b></div>').join('');
    $('orders').innerHTML=rows.map(o=>`<button class="ticket ${o.order_no===active?'active':''}" data-id="${esc(o.order_no)}">
        <span class="ref">${money(o.amount)}</span><span class="badge">${states[o.state]}</span>
        <small>${esc(o.order_no)} · ${o.refunds.length} 笔退款</small></button>`).join('')||'<p>还没有订单</p>';
    const o=rows.find(o=>o.order_no===active);
    if(!o){$('orderView').innerHTML='<h2>创建第一笔订单</h2><p>输入金额创建订单，付款后可以在这里查看退款进度。</p>';return}
    const available=o.amount-o.reserved-o.settled;
    const action=(id,label)=>'<button data-action="'+id+'">'+label+'</button>';
    $('orderView').innerHTML=`<div class="statusline"><h2>订单详情</h2><button class="secondary" data-action="refresh">刷新进度</button></div>
      <div class="meta">订单号 ${esc(o.order_no)}</div>
      <div class="banner ${o.state==='paid'?'':'wait'}"><strong>${money(o.amount)} · ${states[o.state]}</strong>
      ${o.state==='timeout'?'先查这笔订单的付款结果，请勿重复支付。':o.state==='paid'?'可退 '+money(available)+'　处理中 '+money(o.reserved)+'　已退 '+money(o.settled):''}</div>
      ${o.incident?'<p>故障单 '+esc(o.incident)+' · '+(o.ticket_id?'已提交技术支持':'尚未提交')+'</p>':''}
      <div class="row" style="margin:18px 0">
        ${o.state==='new'?action('pay','确认付款'):''}
        ${o.state==='timeout'?action('check','查询付款结果'):''}
        ${o.incident&&!o.ticket_id?action('escalate','提交技术支持'):''}
        ${o.ticket_id?'<button data-ticket="'+esc(o.ticket_id)+'">查看付款工单</button>':''}
        <button class="secondary" data-action="help">联系支持</button>
      </div>
      ${o.state==='paid'&&available>0?'<form class="row" id="refundRequest"><label>退款金额（元）<input name="amount" type="number" step=".01" required min=".01" max="'+(available/100).toFixed(2)+'" value="'+(Math.min(3000,available)/100).toFixed(2)+'"></label><button>申请退款</button></form>':''}
      ${o.refunds.length?'<h2 style="margin-top:24px">退款记录</h2>'+o.refunds.map(refundLine).join(''):''}`;
  }
  async function refresh(){
    rows=await request('transactions');
    active=active||rows[0]?.order_no;
    draw();
  }
  async function run(fn){
    if(busy)return;
    busy=true;shop.inert=true;$('feedback').textContent='';
    try{await fn();await refresh()}
    catch(err){$('feedback').textContent=err.message}
    finally{busy=false;shop.inert=false}
  }
  $('newOrder').onsubmit=e=>{
    e.preventDefault();
    const amount=Math.round(Number(e.target.elements.amount.value)*100);
    run(async()=>{
      const data=await request('checkout',{amount,request:nextKey,integrated:true});
      nextKey=crypto.randomUUID();active=data.order_no;
    });
  };
  $('orderView').onsubmit=e=>{
    e.preventDefault();
    const amount=Math.round(Number(e.target.elements.amount.value)*100);
    if(!confirm('确认向原订单退款 '+money(amount)+'？'))return;
    const path='orders/'+encodeURIComponent(active)+'/refund';
    const key=path+':'+amount;
    const token=sessionStorage.getItem(key)||crypto.randomUUID();
    sessionStorage.setItem(key,token);
    run(async()=>{
      startProgress(amount);
      try{
        const result=await request(path,{amount,request:token});
        watch(result.refund_id);
      }catch(err){
        $('progressNote').textContent=err.message+'。请先核对退款记录。';
        throw err;
      }
      sessionStorage.removeItem(key);
    });
  };
  shop.onclick=e=>{
    const b=e.target.closest('button');
    if(!b||busy)return;
    const {action,id,ticket}=b.dataset;
    if(b.dataset.progress){startProgress(Number(b.dataset.amount));watch(b.dataset.progress);return}
    if(id){active=id;draw();return}
    if(ticket){openTicket(ticket);return}
    if(!action)return;
    if(action==='help'){
      if($('description').value&&!confirm('清空未提交的问题并关联当前订单？'))return;
      resetReportForm();
      tabs(false);$('reportForm').open=true;$('orderNo').value=active;$('refundId').value='';
      $('description').focus();return;
    }
    if(action==='escalate'&&!confirm('向技术支持提交订单号、金额和渠道响应？'))return;
    run(async()=>{
      if(action==='refresh')return;
      const data=await request('checkout/'+encodeURIComponent(active),{action});
      if(action==='escalate')await openTicket(data.ticket_id);
    });
  };
  const cases={
    off:{off:'正常处理'},blind:{blind:'随机抽取'},
    dispatch:{queue:'消费线程在领取前停止',scheduled:'延后 45 秒调度 · 正常对照'},
    channel:{submit_timeout:'渠道受理后返回 504'},
    webhook:{callback:'通知仍在发送队列',delivery_fail:'首次投递失败，等待重试'},
    pay:{pay_timeout:'付款响应超时',pay_reject:'付款被拒绝'}
  };
  const names=Object.assign({},...Object.values(cases));
  function stageChanged(){
    const stage=$('stage').value;
    $('caseLabel').hidden=['off','blind'].includes(stage);
    $('scenario').replaceChildren(...Object.entries(cases[stage]).map(([v,t])=>new Option(t,v)));
    $('caseHint').textContent=stage==='blind'?'下一笔退款从 5 种情形中随机抽取，包含正常调度。请在技术工作台查证后，回到这里揭晓。':stage==='off'?'默认按正常流程处理。':'仅影响下一笔匹配的操作。';
  }
  $('stage').onchange=stageChanged;
  function settings(d){
    $('stage').value=Object.keys(cases).find(k=>d.target in cases[k]);
    stageChanged();
    $('scenario').value=d.target;
    $('trials').innerHTML=d.trials?.length?'<h2 style="margin-top:22px">最近盲测</h2>'+d.trials.map(t=>'<div class="paymentRow">退款尾号 '+esc(t.id.slice(-6))+'　'+(t.ready?'<button class="secondary" data-reveal="'+esc(t.id)+'">揭晓情形</button>':'等待工作台查证')+'</div>').join(''):'';
    $('trials').querySelectorAll('button').forEach(b=>b.onclick=async()=>{
      try{const d=await request('reveal/'+encodeURIComponent(b.dataset.reveal),{});b.replaceWith(names[d.case])}
      catch(e){$('remaining').textContent=e.message}
    });
    $('remaining').textContent=d.target==='off'?'未设置故障':'仅对下一笔匹配操作生效';
    $('recover').innerHTML=d.paused.map(id=>'<div class="paymentRow">退款尾号 '+esc(id.slice(-6))+'　<button data-rid="'+esc(id)+'">恢复处理</button></div>').join('')||'没有待恢复的退款';
  }
  $('openLab').onclick=async()=>{lab.showModal();try{settings(await request('settings'))}catch(e){$('remaining').textContent=e.message}};
  lab.onclick=async e=>{
    const rid=e.target.dataset.rid;
    if(!rid&&!['applyPlan','cancelPlan'].includes(e.target.id))return;
    e.target.disabled=true;
    try{
      settings(rid?await request('resume/'+encodeURIComponent(rid),{}):await request('settings',{target:e.target.id==='applyPlan'?$('scenario').value:'off'}));
      if(rid)await refresh();
      else lab.close();
    }catch(err){$('remaining').textContent=err.message}
    finally{e.target.disabled=false}
  };
  $('ordersTab').onclick=()=>{tabs(true);run(async()=>{})};
  $('ticketsTab').onclick=()=>openTicket();
  $('shopNav').hidden=false;

  // The ticket view also updates browser history while loading.
  if(window.openOrders){tabs(true);run(async()=>{})}
  else tabs(false);
})();
