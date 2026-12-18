const $ = (id) => document.getElementById(id);

let currentRequestId = "";
let selectedTicketId = "";

function setResult(element, message, type = "") {
  element.textContent = message;
  element.className = `result ${type}`.trim();
}

function showJson(element, data, type = "") {
  element.replaceChildren();
  element.className = `result ${type}`.trim();
  const pre = document.createElement("pre");
  pre.textContent = JSON.stringify(data, null, 2);
  element.appendChild(pre);
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
  });
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = { error: "服务端返回了非 JSON 响应" };
  }
  return { response, data };
}

function newIdempotencyKey() {
  const random = Math.random().toString(16).slice(2, 10);
  return `ui-${Date.now()}-${random}`;
}

function setFailureRequest(requestId) {
  currentRequestId = requestId || "";
  $("request-id").value = currentRequestId;
  $("create-ticket").disabled = !currentRequestId;
  if (currentRequestId) {
    $("ticket-form-card").scrollIntoView({ behavior: "smooth", block: "center" });
  }
}

function formatAmount(minor) {
  return `${minor} 分（${(Number(minor) / 100).toFixed(2)} 元）`;
}

async function sendRegistration() {
  const button = $("send-request");
  button.disabled = true;
  setResult($("request-result"), "正在发送真实 HTTP 请求…");
  try {
    const { response, data } = await requestJson("/api/sandbox/registrations", {
      method: "POST",
      body: $("request-body").value,
    });

    if (response.ok) {
      setFailureRequest("");
      showJson($("request-result"), {
        http_status: response.status,
        accepted: data.accepted,
        message: "合法请求通过校验；成功调用不会写入失败记录表。",
      }, "success");
    } else {
      setFailureRequest(data.request_id);
      showJson($("request-result"), {
        http_status: response.status,
        request_id: data.request_id,
        error_code: data.error_code,
        error: data.error,
        observed_fields: data.observed_fields,
        field_errors: data.field_errors,
      }, "error");
    }
  } catch (error) {
    setFailureRequest("");
    setResult($("request-result"), `请求失败：${error.message}`, "error");
  } finally {
    button.disabled = false;
  }
}

function orderButton(order) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "order-choice";
  button.dataset.orderNo = order.order_no;
  const title = document.createElement("strong");
  title.textContent = `${order.order_no} · ${order.status}`;
  const meta = document.createElement("small");
  meta.textContent = `可退 ${formatAmount(order.available_refund_amount_minor)}`;
  button.append(title, meta);
  button.addEventListener("click", () => selectOrder(order.order_no));
  return button;
}

async function loadOrders(preferredOrderNo = "") {
  const list = $("order-list");
  list.textContent = "加载中…";
  try {
    const { response, data } = await requestJson("/api/sandbox/orders");
    if (!response.ok) {
      showJson($("order-detail"), data, "error");
      return;
    }
    const orders = data.data || [];
    list.replaceChildren();
    if (!orders.length) {
      list.textContent = "暂无订单，请先运行 scripts/reset_demo_data.py。";
      return;
    }
    orders.forEach((order) => list.appendChild(orderButton(order)));
    const selected = preferredOrderNo || $("refund-order-no").value.trim() || orders[0].order_no;
    await selectOrder(selected);
  } catch (error) {
    list.textContent = `订单列表加载失败：${error.message}`;
  }
}

async function selectOrder(orderNo) {
  const normalized = orderNo.trim();
  $("refund-order-no").value = normalized;
  const detail = $("order-detail");
  setResult(detail, "加载订单和退款历史…");
  try {
    const [orderResult, refundResult] = await Promise.all([
      requestJson(`/api/sandbox/orders/${encodeURIComponent(normalized)}`),
      requestJson(`/api/sandbox/orders/${encodeURIComponent(normalized)}/refunds`),
    ]);
    if (!orderResult.response.ok) {
      showJson(detail, orderResult.data, "error");
      return;
    }
    showJson(detail, {
      order: orderResult.data.data,
      refunds: refundResult.response.ok ? refundResult.data.data : refundResult.data,
    });
  } catch (error) {
    setResult(detail, `订单详情加载失败：${error.message}`, "error");
  }
}

async function submitRefund(event) {
  event.preventDefault();
  const button = $("send-refund");
  button.disabled = true;
  setResult($("refund-result"), "正在开启数据库事务并获取订单行锁…");

  const idempotencyKey = $("idempotency-key").value.trim();
  const payload = {
    order_no: $("refund-order-no").value.trim(),
    amount_minor: Number($("refund-amount").value),
    currency: $("refund-currency").value.trim(),
  };

  try {
    const { response, data } = await requestJson("/api/sandbox/refunds", {
      method: "POST",
      headers: { "Idempotency-Key": idempotencyKey },
      body: JSON.stringify(payload),
    });

    if (response.ok) {
      setFailureRequest("");
      showJson($("refund-result"), {
        http_status: response.status,
        created: data.created,
        message: data.created ? "退款已提交并更新订单金额。" : "相同幂等键重放，返回原退款单。",
        refund: data.data,
      }, "success");
      await loadOrders(payload.order_no);
    } else {
      setFailureRequest(data.request_id);
      showJson($("refund-result"), {
        http_status: response.status,
        request_id: data.request_id,
        error_code: data.error_code,
        error: data.error,
        business_context: data.business_context,
      }, "error");
    }
  } catch (error) {
    setFailureRequest("");
    setResult($("refund-result"), `退款请求失败：${error.message}`, "error");
  } finally {
    button.disabled = false;
  }
}

async function createTicket(event) {
  event.preventDefault();
  const button = $("create-ticket");
  button.disabled = true;
  setResult($("ticket-result"), "正在保存工单…");
  try {
    const { response, data } = await requestJson("/api/tickets", {
      method: "POST",
      body: JSON.stringify({
        request_id: $("request-id").value.trim(),
        description: $("description").value.trim(),
      }),
    });

    if (!response.ok) {
      showJson($("ticket-result"), data, "error");
      return;
    }

    const ticket = data.data;
    showJson($("ticket-result"), {
      created: data.created,
      http_status: response.status,
      ticket_id: ticket.ticket_id,
      request_id: ticket.request_id,
      status: ticket.status,
    }, data.created ? "success" : "");
    selectedTicketId = ticket.ticket_id;
    await loadTickets();
    await openTicket(ticket.ticket_id);
  } catch (error) {
    setResult($("ticket-result"), `工单提交失败：${error.message}`, "error");
  } finally {
    button.disabled = false;
  }
}

function ticketButton(ticket) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "ticket-choice";
  button.setAttribute("aria-pressed", String(ticket.ticket_id === selectedTicketId));

  const title = document.createElement("strong");
  title.textContent = `${ticket.ticket_id} · HTTP ${ticket.status_code ?? "-"}`;
  const desc = document.createElement("small");
  desc.textContent = ticket.description || ticket.error_summary || "";
  const meta = document.createElement("small");
  meta.textContent = `${ticket.request_id} · ${ticket.status}`;

  button.append(title, desc, meta);
  button.addEventListener("click", () => openTicket(ticket.ticket_id));
  return button;
}

async function loadTickets() {
  const list = $("ticket-list");
  list.textContent = "加载中…";
  try {
    const { data } = await requestJson("/api/tickets");
    const tickets = data.data || [];
    list.replaceChildren();
    if (!tickets.length) {
      const empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "还没有工单。";
      list.appendChild(empty);
      return;
    }
    tickets.forEach((ticket) => list.appendChild(ticketButton(ticket)));
  } catch (error) {
    list.textContent = `工单列表加载失败：${error.message}`;
  }
}

function detailBlock(title, value) {
  const block = document.createElement("div");
  block.className = "detail-block";
  const heading = document.createElement("h3");
  heading.textContent = title;
  const pre = document.createElement("pre");
  pre.textContent = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  block.append(heading, pre);
  return block;
}

async function openTicket(ticketId) {
  selectedTicketId = ticketId;
  await loadTickets();
  const detail = $("ticket-detail");
  detail.textContent = "加载工单详情…";

  try {
    const [ticketResult, failureResult] = await Promise.all([
      requestJson(`/api/tickets/${encodeURIComponent(ticketId)}`),
      requestJson(`/api/tickets/${encodeURIComponent(ticketId)}/failure`),
    ]);

    if (!ticketResult.response.ok) {
      showJson(detail, ticketResult.data, "error");
      return;
    }

    detail.replaceChildren();
    detail.append(
      detailBlock("工单", ticketResult.data.data),
      detailBlock(
        "关联脱敏失败证据（含退款业务快照）",
        failureResult.response.ok ? failureResult.data.data : failureResult.data,
      ),
    );
  } catch (error) {
    setResult(detail, `详情加载失败：${error.message}`, "error");
  }
}

$("send-request").addEventListener("click", sendRegistration);
$("ticket-form").addEventListener("submit", createTicket);
$("refresh-tickets").addEventListener("click", loadTickets);
$("fill-valid").addEventListener("click", () => {
  $("request-body").value = JSON.stringify({ email: "demo@example.test" }, null, 2);
});

$("refresh-orders").addEventListener("click", () => loadOrders());
$("order-list").addEventListener("click", (event) => {
  const button = event.target.closest(".order-choice");
  if (button?.dataset.orderNo) selectOrder(button.dataset.orderNo);
});
$("refund-form").addEventListener("submit", submitRefund);
$("regenerate-key").addEventListener("click", () => {
  $("idempotency-key").value = newIdempotencyKey();
});
$("fill-over-refund").addEventListener("click", () => {
  $("refund-order-no").value = "ORDER-PARTIAL-001";
  $("refund-amount").value = "8000";
  $("idempotency-key").value = newIdempotencyKey();
  selectOrder("ORDER-PARTIAL-001");
});
$("fill-valid-refund").addEventListener("click", () => {
  $("refund-order-no").value = "ORDER-PAID-001";
  $("refund-amount").value = "1000";
  $("idempotency-key").value = newIdempotencyKey();
  selectOrder("ORDER-PAID-001");
});
$("fill-closed-refund").addEventListener("click", () => {
  $("refund-order-no").value = "ORDER-CLOSED-001";
  $("refund-amount").value = "100";
  $("idempotency-key").value = newIdempotencyKey();
  selectOrder("ORDER-CLOSED-001");
});

$("idempotency-key").value = newIdempotencyKey();
loadOrders("ORDER-PARTIAL-001");
loadTickets();
