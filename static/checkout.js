// Loaded by the disposable merchant demo only.
(()=>{
  const panel=document.getElementById('checkout');
  const list=panel.querySelector('article'), form=panel.querySelector('form');
  let key=crypto.randomUUID();
  const labels={new:'待付款',paid:'已付款',timeout:'付款结果待确认',rejected:'付款被拒绝'};
  async function request(path,body){
    const res=await fetch('/lab/checkout'+path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});
    const data=await res.json();
    if(!res.ok)throw Error(typeof data.detail==='string'?data.detail:'请核对订单信息');
    return data;
  }
  async function render(){
    const orders=await request('');
    list.innerHTML=orders.map(o=>{
      const action=(id,label)=>'<button data-action="'+id+'">'+label+'</button>';
      return `<div class="paymentRow" data-order="${esc(o.order_no)}">
        <div class="row"><b>¥${(o.amount/100).toFixed(2)}</b><span class="badge">${labels[o.state]}</span>
        <small>${esc(o.order_no)}</small></div>
        ${o.incident?`<p>自动故障单 ${esc(o.incident)} · ${o.outcome==='timeout'?'渠道响应超时':'渠道拒绝付款'} · ${o.ticket_id?'已提交技术支持':'仅商家可见'}</p>`:''}
        ${o.state==='timeout'?'<p>请先查付款结果，避免重复支付。</p>':''}
        <div class="row">
          ${o.state==='new'?action('pay','模拟付款'):''}
          ${o.state==='timeout'?action('check','查询付款结果'):''}
          ${o.state==='paid'?action('refund','申请全额退款'):''}
          ${!o.incident?'':o.ticket_id?'<button class="secondary" data-ticket="'+esc(o.ticket_id)+'">查看工单</button>':action('escalate','提交技术支持')}
        </div></div>`;
    }).join('')||'<p class="muted">还没有模拟订单。</p>';
  }
  async function run(btn,fn){
    if(btn.disabled)return;
    btn.disabled=true;
    const note=panel.querySelector('output');
    note.textContent='';
    try{await fn();await render()}
    catch(err){note.textContent=err.message}
    finally{btn.disabled=false}
  }
  form.onsubmit=e=>{
    e.preventDefault();
    const amount=Math.round(Number(form.elements.amount.value)*100);
    const outcome=form.elements.outcome.value;
    run(form.querySelector('button'),async()=>{
      await request('',{request:key,amount,outcome});
      key=crypto.randomUUID();
    });
  };
  list.onclick=e=>{
    const btn=e.target.closest('button');
    if(!btn)return;
    if(btn.dataset.ticket){panel.open=false;showDetail(btn.dataset.ticket);return}
    const action=btn.dataset.action;
    const order=btn.closest('[data-order]').dataset.order;
    if(action==='refund'){
      if(!confirm('确认对这笔模拟订单全额退款？'))return;
      return run(btn,async()=>{
        const detail=await api('/api/sandbox/orders/'+encodeURIComponent(order));
        const res=await fetch('/api/sandbox/refunds',{method:'POST',
          headers:{'Content-Type':'application/json','Idempotency-Key':'full-refund-'+order},
          body:JSON.stringify({order_no:order,amount_minor:detail.total_amount_minor,currency:'CNY'})});
        const data=await res.json();
        if(!res.ok)throw Error('退款未完成，请核对订单或新建工单。');
        panel.querySelector('output').textContent=(data.created?'退款成功 · ':'已退款 · ')+data.data.refund_id;
      });
    }
    if(action==='escalate'&&!confirm('将订单号、金额和渠道反馈提交给技术支持？'))return;
    run(btn,async()=>{
      const result=await request('/'+encodeURIComponent(order),{action});
      if(action==='escalate'){await showDetail(result.ticket_id);panel.open=false}
    });
  };
  panel.ontoggle=()=>{if(panel.open)render().catch(err=>panel.querySelector('output').textContent=err.message)};
  panel.hidden=false;
})();
