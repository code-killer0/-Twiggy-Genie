document.addEventListener('DOMContentLoaded', () => {
    const ALL_ALLERGENS = ['peanut', 'dairy', 'shellfish', 'gluten', 'soy', 'egg', 'tree_nut'];
    const CITIES = ['Bengaluru', 'Mumbai', 'Delhi', 'Hyderabad', 'Pune', 'Chennai'];

    let authToken = localStorage.getItem('twiggy_token') || '';
    let currentUser = null;
    let currentThreadId = 'thread_' + Math.random().toString(36).slice(2, 10);
    let threads = [];
    let orderStream = null;
    let lastKnownStatuses = {};
    let voiceTtsEnabled = false;
    let activeAudio = null;

    const messagesContainer = document.getElementById('messages-container');
    const inputForm = document.getElementById('input-form');
    const chatInput = document.getElementById('chat-input');
    const clearChatBtn = document.getElementById('clear-chat-btn');
    const newChatBtn = document.getElementById('new-chat-btn');
    const threadList = document.getElementById('thread-list');
    const modalOverlay = document.getElementById('modal-overlay');
    const modalCard = document.getElementById('modal-card');
    const micBtn = document.getElementById('mic-btn');
    const voiceTtsBtn = document.getElementById('voice-tts-btn');

    function escapeHtml(str) {
        return String(str || '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;');
    }

    function stripRedundantTextForBoxes(text) {
        if (!text) return '';
        const lines = text.split('\n');
        const kept = [];
        for (const line of lines) {
            const trimmed = line.trim();
            // Remove markdown table rows and divider lines since boxes already display every dish
            if (trimmed.startsWith('|') && trimmed.endsWith('|')) continue;
            if (/^[\|\s:\-]+$/.test(trimmed) && trimmed.includes('|')) continue;
            // Remove redundant bulleted dish lines containing ₹ prices when dish boxes are shown
            if (/^[\*\-•]\s+.*₹\s*\d+/.test(trimmed)) continue;
            kept.push(line);
        }
        return kept.join('\n').replace(/\n{3,}/g, '\n\n').trim();
    }

    function renderMarkdown(text) {
        const lines = String(text || '').split('\n');
        let out = [];
        let i = 0;
        while (i < lines.length) {
            if (lines[i].trim().startsWith('|') && i + 1 < lines.length && /^\|[\s:\-|]+\|?$/.test(lines[i + 1].trim())) {
                const headers = lines[i].trim().replace(/^\||\|$/g, '').split('|').map(s => escapeHtml(s.trim()));
                i += 2;
                const rows = [];
                while (i < lines.length && lines[i].trim().startsWith('|')) {
                    const cells = lines[i].trim().replace(/^\||\|$/g, '').split('|').map(s => escapeHtml(s.trim()));
                    rows.push(cells);
                    i++;
                }
                const thead = `<thead><tr>${headers.map(h => `<th>${h}</th>`).join('')}</tr></thead>`;
                const tbody = `<tbody>${rows.map(r => `<tr>${r.map(c => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody>`;
                out.push(`<table class="chat-table">${thead}${tbody}</table>`);
                continue;
            }
            let ln = escapeHtml(lines[i]);
            ln = ln.replace(/`([^`]+)`/g, '<code>$1</code>');
            ln = ln.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
            out.push(ln);
            i++;
        }
        return out.join('<br>');
    }

    function humanizeToolCall(name, args) {
        const a = args || {};
        const labels = {
            search_restaurants: '🔍 Searching nearby kitchens',
            get_menu: '📋 Opening restaurant menu',
            add_to_cart: '🛒 Adding to your cart',
            view_cart: '👀 Checking your cart',
            preview_order: '🧾 Preparing order summary',
            place_order: '✅ Placing your order',
            track_order: '🛵 Checking delivery status',
            cancel_order: '❌ Cancelling order',
        };
        const tags = [];
        if (a.query) tags.push(`Looking for "${a.query}"`);
        if (a.cuisine) tags.push(a.cuisine);
        if (a.veg_only) tags.push('Veg only');
        if (a.diet) tags.push(`Diet: ${a.diet}`);
        if (a.max_price) tags.push(`Under ₹${a.max_price}`);
        if (a.max_eta_minutes) tags.push(`Within ${a.max_eta_minutes} mins`);
        if (a.spice_min) tags.push(`Spice ${a.spice_min}+/5`);
        if (a.restaurant_id) tags.push(`Kitchen ${a.restaurant_id}`);
        if (a.quantity && a.quantity > 1) tags.push(`Qty ${a.quantity}`);
        if (a.confirm_high_value) tags.push('High-value confirmed');
        if (a.order_id) tags.push(`Order ${a.order_id}`);
        return {
            title: labels[name] || `⚙️ ${name.replace(/_/g, ' ')}`,
            tags,
        };
    }

    function humanizeToolSummary(name, summary) {
        if (!summary) return '';
        if (name === 'search_restaurants') {
            const m = summary.match(/Found (\d+) open restaurants/);
            if (m) return `Found ${m[1]} matching restaurants near you`;
        }
        return summary.replace(/\(total matches:\s*\d+\)/i, '').trim();
    }

    async function speakText(text) {
        if (!voiceTtsEnabled || !text || !text.trim()) return;
        try {
            if (activeAudio) {
                activeAudio.pause();
                activeAudio = null;
            }
            const res = await apiFetch('/api/tts', {
                method: 'POST',
                body: JSON.stringify({ text }),
            });
            if (res.ok) {
                const blob = await res.blob();
                const audioUrl = URL.createObjectURL(blob);
                activeAudio = new Audio(audioUrl);
                activeAudio.onended = () => URL.revokeObjectURL(audioUrl);
                await activeAudio.play();
                return;
            }
        } catch (_) {}
        if ('speechSynthesis' in window) {
            window.speechSynthesis.cancel();
            const utter = new SpeechSynthesisUtterance(text.replace(/[*`#]/g, ''));
            window.speechSynthesis.speak(utter);
        }
    }

    async function apiFetch(url, options = {}) {
        const headers = Object.assign({}, options.headers || {});
        if (authToken) headers['Authorization'] = `Bearer ${authToken}`;
        if (options.body && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
        const res = await fetch(url, Object.assign({}, options, { headers }));
        if (res.status === 401 && url !== '/api/auth/demo') {
            await ensureSession();
            headers['Authorization'] = `Bearer ${authToken}`;
            return fetch(url, Object.assign({}, options, { headers }));
        }
        return res;
    }

    async function ensureSession() {
        if (authToken) {
            const res = await fetch('/api/profile', { headers: { Authorization: `Bearer ${authToken}` } });
            if (res.ok) {
                const data = await res.json();
                currentUser = data.user;
                return;
            }
        }
        const demoRes = await fetch('/api/auth/demo', { method: 'POST' });
        const demoData = await demoRes.json();
        authToken = demoData.token;
        currentUser = demoData.user;
        localStorage.setItem('twiggy_token', authToken);
    }

    function renderProfile() {
        if (!currentUser) return;
        document.getElementById('nav-city').textContent = currentUser.city;
        document.getElementById('nav-address').textContent = currentUser.address;
        document.getElementById('nav-user-name').textContent = currentUser.name.split(' ')[0];
        const heroCity = document.getElementById('hero-city-name');
        if (heroCity) heroCity.textContent = currentUser.city;

        const pills = document.getElementById('nav-diet-pills');
        pills.innerHTML = '';

        const dietChip = document.createElement('span');
        dietChip.className = 'diet-chip veg';
        dietChip.textContent = currentUser.diet.toUpperCase();
        pills.appendChild(dietChip);

        const budgetChip = document.createElement('span');
        budgetChip.className = 'diet-chip budget';
        budgetChip.textContent = `Budget ₹${currentUser.budget}`;
        pills.appendChild(budgetChip);

        (currentUser.allergens || []).forEach((a) => {
            const ac = document.createElement('span');
            ac.className = 'diet-chip allergen';
            ac.textContent = `No ${a}`;
            pills.appendChild(ac);
        });
    }

    async function loadTopRestaurants() {
        const strip = document.getElementById('restaurant-strip');
        if (!strip) return;
        const res = await apiFetch('/api/restaurants?limit=6');
        if (!res.ok) return;
        const data = await res.json();
        const restaurants = data.restaurants || [];
        strip.innerHTML = '';
        if (restaurants.length === 0) {
            strip.innerHTML = '<div class="empty-strip">No matching open restaurants found for your filters.</div>';
            return;
        }
        restaurants.forEach((r) => {
            const card = document.createElement('div');
            card.className = 'swiggy-rest-card';
            card.innerHTML = `
                <div class="rest-banner">
                    <span class="rest-offer-tag">FROM ₹${Math.round(r.starting_price || 150)}</span>
                    <span class="rest-cuisine-badge">${escapeHtml(r.cuisine)}</span>
                </div>
                <div class="rest-body">
                    <div class="rest-title">${escapeHtml(r.name)}</div>
                    <div class="rest-meta">
                        <span class="rating-pill">★ ${r.rating}</span>
                        <span>• ${r.estimated_min_eta_minutes} mins</span>
                    </div>
                    <div class="rest-sub">${r.matching_dish_count} safe dishes · ${r.distance_km} km</div>
                </div>
            `;
            card.onclick = () => sendMessage(`Show me the safe menu for ${r.name} (${r.id})`);
            strip.appendChild(card);
        });
    }

    async function quickAddDish(dishId) {
        const res = await apiFetch('/api/cart/items', {
            method: 'POST',
            body: JSON.stringify({ dish_id: dishId, quantity: 1 }),
        });
        const data = await res.json();
        if (!res.ok) {
            alert(data.detail || 'Could not add dish');
            return;
        }
        renderCart(data);
    }

    async function refreshCart() {
        const res = await apiFetch('/api/cart');
        if (!res.ok) return;
        renderCart(await res.json());
    }

    function renderCart(cart) {
        const container = document.getElementById('cart-items-container');
        const summary = document.getElementById('cart-summary-box');
        const warningEl = document.getElementById('cart-warning');
        const restLabel = document.getElementById('cart-restaurant-label');
        container.innerHTML = '';

        if (!cart || !cart.items || cart.items.length === 0) {
            restLabel.textContent = 'From Twiggy Kitchens';
            container.innerHTML = `
                <div class="empty-box">
                    <div class="empty-icon">🛒</div>
                    <div class="empty-title">Your cart is empty</div>
                    <div class="empty-sub">Good food is always cooking! Ask Genie or click ADD on any dish card.</div>
                </div>`;
            summary.classList.add('hidden');
            return;
        }

        restLabel.textContent = (cart.restaurants || []).join(', ') || 'Twiggy Kitchen';

        cart.items.forEach((item) => {
            const vegClass = item.veg_type === 'nonveg' ? 'nonveg' : (item.veg_type === 'egg' ? 'egg' : '');
            const card = document.createElement('div');
            card.className = 'cart-item-card';
            card.innerHTML = `
                <div>
                    <div class="cart-item-title">
                        <span class="fssai-icon ${vegClass}"></span>
                        <span>${escapeHtml(item.name)}</span>
                    </div>
                    <div class="cart-item-sub">${escapeHtml(item.restaurant_name)} · ₹${item.line_total} · ${item.eta_minutes}m</div>
                </div>
                <div class="swiggy-stepper">
                    <button data-act="dec">-</button>
                    <span>${item.quantity}</span>
                    <button data-act="inc">+</button>
                </div>
            `;
            card.querySelector('[data-act="dec"]').onclick = () => updateCartQty(item.dish_id, item.quantity - 1);
            card.querySelector('[data-act="inc"]').onclick = () => updateCartQty(item.dish_id, item.quantity + 1);
            container.appendChild(card);
        });

        document.getElementById('cart-eta').textContent = `${cart.eta_minutes} mins`;
        document.getElementById('cart-total').textContent = `₹${cart.total.toFixed(0)}`;
        summary.classList.remove('hidden');

        if (cart.requires_high_value_confirmation) {
            warningEl.textContent = '⚠️ Above ₹2,000 — explicit re-confirmation required before checkout.';
            warningEl.classList.remove('hidden');
        } else if (cart.exceeds_user_budget) {
            warningEl.textContent = `ℹ️ Above your ₹${cart.user_budget} default budget.`;
            warningEl.classList.remove('hidden');
        } else {
            warningEl.classList.add('hidden');
        }
    }

    async function updateCartQty(dishId, qty) {
        const res = await apiFetch(`/api/cart/items/${dishId}`, {
            method: 'PATCH',
            body: JSON.stringify({ quantity: qty }),
        });
        if (res.ok) renderCart(await res.json());
    }

    function renderOrders(orders) {
        const container = document.getElementById('orders-container');
        container.innerHTML = '';
        if (!orders || orders.length === 0) {
            container.innerHTML = '<div class="empty-box compact">No active orders yet.</div>';
            return;
        }
        const stages = ['PLACED', 'ACCEPTED', 'PREPARING', 'OUT_FOR_DELIVERY', 'DELIVERED'];
        orders.forEach((o) => {
            const idx = stages.indexOf(o.status);
            const card = document.createElement('div');
            card.className = 'order-card';
            const bars = stages
                .map((_, i) => `<div class="order-step-bar ${idx >= i && o.status !== 'CANCELLED' ? 'active' : ''}"></div>`)
                .join('');
            const canCancel = ['PLACED', 'ACCEPTED', 'PREPARING'].includes(o.status);
            card.innerHTML = `
                <div class="order-top">
                    <span>${escapeHtml(o.order_id)}</span>
                    <span class="order-status-pill ${escapeHtml(o.status)}">${escapeHtml(o.status)}</span>
                </div>
                <div class="cart-item-sub">${(o.items || []).map(i => `${i.quantity}× ${escapeHtml(i.name)}`).join(', ')}</div>
                <div class="cart-item-sub">₹${o.total} · ${escapeHtml(o.delivery_address)}</div>
                <div class="order-steps">${bars}</div>
                ${canCancel ? `<button class="secondary-btn" style="padding:4px 8px;font-size:0.72rem;" data-cancel="${escapeHtml(o.order_id)}">Cancel Order</button>` : ''}
            `;
            const cBtn = card.querySelector('[data-cancel]');
            if (cBtn) {
                cBtn.onclick = async () => {
                    const r = await apiFetch(`/api/orders/${o.order_id}/cancel`, { method: 'POST', body: JSON.stringify({}) });
                    if (r.ok) refreshOrders();
                };
            }
            container.appendChild(card);
        });
    }

    async function refreshOrders() {
        const res = await apiFetch('/api/orders');
        if (res.ok) {
            const data = await res.json();
            renderOrders(data.orders || []);
        }
    }

    function connectOrderStream() {
        if (orderStream) orderStream.close();
        if (!authToken) return;
        orderStream = new EventSource(`/api/orders/stream?token=${encodeURIComponent(authToken)}`);
        orderStream.onmessage = (e) => {
            try {
                const evt = JSON.parse(e.data);
                if (evt.type === 'snapshot') {
                    (evt.orders || []).forEach((o) => { lastKnownStatuses[o.order_id] = o.status; });
                    renderOrders(evt.orders || []);
                } else if (evt.type === 'order_update' && evt.order) {
                    const o = evt.order;
                    const prev = lastKnownStatuses[o.order_id];
                    lastKnownStatuses[o.order_id] = o.status;
                    refreshOrders();
                    if (prev && prev !== o.status) {
                        appendSystemNotification(`🛵 Live Order Update: **${o.order_id}** is now **${o.status}**`);
                    }
                }
            } catch (_) {}
        };
    }

    function appendSystemNotification(markdownText) {
        const div = document.createElement('div');
        div.className = 'message assistant';
        div.innerHTML = `<div class="avatar">🛵</div><div class="message-content"><p>${renderMarkdown(markdownText)}</p></div>`;
        messagesContainer.appendChild(div);
        messagesContainer.scrollTop = messagesContainer.scrollHeight;
    }

    function renderDishCardsInto(container, dishes) {
        if (!dishes || dishes.length === 0) return;
        const grid = document.createElement('div');
        grid.className = 'dish-cards-grid';
        dishes.slice(0, 6).forEach((d) => {
            const vegClass = d.veg_type === 'nonveg' ? 'nonveg' : (d.veg_type === 'egg' ? 'egg' : '');
            const card = document.createElement('div');
            card.className = 'swiggy-dish-card';
            card.innerHTML = `
                <div class="dish-left">
                    <div class="dish-badges-row">
                        <span class="fssai-icon ${vegClass}"></span>
                        ${d.jain_friendly ? '<span class="jain-tag">JAIN</span>' : ''}
                        <span class="dish-rest">${escapeHtml(d.restaurant_name || '')}</span>
                    </div>
                    <div class="dish-name">${escapeHtml(d.name)}</div>
                    <div class="dish-meta">₹${d.price} · ${d.eta_minutes} mins · Spice ${d.spice_level}/5</div>
                </div>
                <button class="swiggy-add-btn">ADD</button>
            `;
            card.querySelector('.swiggy-add-btn').onclick = () => quickAddDish(d.id);
            grid.appendChild(card);
        });
        container.appendChild(grid);
    }

    function appendMessage(role, text, toolTrace = []) {
        const div = document.createElement('div');
        div.className = `message ${role}`;
        const avatar = document.createElement('div');
        avatar.className = 'avatar';
        avatar.textContent = role === 'user' ? '👤' : '🧞';
        const content = document.createElement('div');
        content.className = 'message-content';

        if (toolTrace && toolTrace.length > 0) {
            const tList = document.createElement('div');
            tList.className = 'tool-trace-list';
            toolTrace.forEach((t) => tList.appendChild(buildToolPill(t.tool || t.name, t.args, t.ok, t.summary || t.error)));
            content.appendChild(tList);
        }

        const p = document.createElement('p');
        p.innerHTML = renderMarkdown(text);
        content.appendChild(p);
        div.appendChild(avatar);
        div.appendChild(content);
        messagesContainer.appendChild(div);
        messagesContainer.scrollTop = messagesContainer.scrollHeight;
    }

    function buildToolPill(name, args, ok, summary) {
        const friendly = humanizeToolCall(name, args);
        const niceSummary = humanizeToolSummary(name, summary);
        const pill = document.createElement('div');
        pill.className = `tool-pill ${ok === true ? 'ok' : ok === false ? 'err' : ''}`;
        const tagsHtml = friendly.tags.length
            ? `<div class="tool-pill-badges">${friendly.tags.map(t => `<span class="tool-filter-tag">${escapeHtml(t)}</span>`).join('')}</div>`
            : '';
        pill.innerHTML = `
            <div class="tool-pill-head">
                <span>${escapeHtml(friendly.title)}</span>
                <span>
                    <button type="button" class="tool-raw-toggle">Details</button>
                    <span class="pill-state">${ok === true ? '✓' : ok === false ? '✗' : '⏳'}</span>
                </span>
            </div>
            ${tagsHtml}
            <div class="tool-pill-res ${niceSummary ? '' : 'hidden'}">${escapeHtml(niceSummary)}</div>
            <div class="tool-pill-args hidden">${escapeHtml(name)}(${escapeHtml(JSON.stringify(args || {}))})</div>
        `;
        const toggleBtn = pill.querySelector('.tool-raw-toggle');
        const rawEl = pill.querySelector('.tool-pill-args');
        toggleBtn.onclick = () => rawEl.classList.toggle('hidden');
        return pill;
    }

    async function sendMessage(text) {
        if (!text.trim()) return;
        appendMessage('user', text);

        const div = document.createElement('div');
        div.className = 'message assistant';
        div.innerHTML = `<div class="avatar">🧞</div><div class="message-content"><div class="tool-trace-list"></div><p><em>Genie is checking kitchens...</em></p><div class="dish-mount"></div></div>`;
        messagesContainer.appendChild(div);
        messagesContainer.scrollTop = messagesContainer.scrollHeight;

        const traceList = div.querySelector('.tool-trace-list');
        const textP = div.querySelector('p');
        const dishMount = div.querySelector('.dish-mount');
        const activePills = {};
        let fullText = '';
        let renderedDishes = false;

        const res = await apiFetch('/api/chat', {
            method: 'POST',
            body: JSON.stringify({ message: text, thread_id: currentThreadId }),
        });

        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';

        while (true) {
            const { value, done } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            const lines = buffer.split('\n');
            buffer = lines.pop();

            for (const line of lines) {
                if (!line.trim().startsWith('data:')) continue;
                const payload = JSON.parse(line.replace('data:', '').trim());
                if (payload.type === 'tool_call') {
                    const pill = buildToolPill(payload.name, payload.args, null, 'Running...');
                    activePills[payload.name] = pill;
                    traceList.appendChild(pill);
                } else if (payload.type === 'tool_result') {
                    const pill = activePills[payload.name];
                    if (pill) {
                        pill.className = `tool-pill ${payload.ok ? 'ok' : 'err'}`;
                        pill.querySelector('.pill-state').textContent = payload.ok ? '✓' : '✗';
                        const resEl = pill.querySelector('.tool-pill-res');
                        resEl.textContent = humanizeToolSummary(payload.name, payload.summary || '');
                        resEl.classList.remove('hidden');
                    }
                    if (payload.cart) renderCart(payload.cart);
                    if (!renderedDishes && payload.restaurants && payload.restaurants.length > 0) {
                        const collected = [];
                        payload.restaurants.forEach((r) => {
                            (r.top_matching_dishes || []).slice(0, 2).forEach((d) => {
                                collected.push(Object.assign({}, d, { restaurant_name: r.name }));
                            });
                        });
                        if (collected.length > 0) {
                            renderDishCardsInto(dishMount, collected);
                            renderedDishes = true;
                        }
                    }
                    if (!renderedDishes && payload.menu_dishes && payload.menu_dishes.length > 0) {
                        renderDishCardsInto(dishMount, payload.menu_dishes.filter(d => d.safe_for_user));
                        renderedDishes = true;
                    }
                } else if (payload.type === 'token') {
                    fullText += payload.content;
                    const display = renderedDishes ? stripRedundantTextForBoxes(fullText) : fullText;
                    textP.innerHTML = renderMarkdown(display);
                } else if (payload.type === 'state') {
                    if (payload.cart) renderCart(payload.cart);
                    if (payload.orders) renderOrders(payload.orders);
                } else if (payload.type === 'error') {
                    fullText += `\nError: ${payload.content}`;
                    textP.innerHTML = renderMarkdown(fullText);
                }
                messagesContainer.scrollTop = messagesContainer.scrollHeight;
            }
        }

        const finalDisplay = renderedDishes ? stripRedundantTextForBoxes(fullText) : fullText;
        if (!finalDisplay && !renderedDishes) {
            textP.innerHTML = renderMarkdown('Done.');
        } else if (!finalDisplay && renderedDishes) {
            textP.classList.add('hidden');
        } else {
            textP.innerHTML = renderMarkdown(finalDisplay);
        }
        if (voiceTtsEnabled) {
            speakText(finalDisplay || 'Here are the matching dishes you can add to your cart.');
        }
        await refreshThreads();
    }

    async function refreshThreads() {
        const res = await apiFetch('/api/threads');
        if (!res.ok) return;
        const data = await res.json();
        threads = data.threads || [];
        if (!threads.includes(currentThreadId)) threads.unshift(currentThreadId);
        threadList.innerHTML = '';
        threads.forEach((tid) => {
            const li = document.createElement('li');
            li.className = `thread-item ${tid === currentThreadId ? 'active' : ''}`;
            li.innerHTML = `<span>💬 ${escapeHtml(tid)}</span><button class="thread-del">✕</button>`;
            li.onclick = async (e) => {
                if (e.target.classList.contains('thread-del')) {
                    await apiFetch(`/api/history/${tid}`, { method: 'DELETE' });
                    if (tid === currentThreadId) currentThreadId = 'thread_' + Math.random().toString(36).slice(2, 10);
                    await refreshThreads();
                    await loadHistory();
                    return;
                }
                currentThreadId = tid;
                await refreshThreads();
                await loadHistory();
            };
            threadList.appendChild(li);
        });
    }

    async function loadHistory() {
        const hero = messagesContainer.querySelector('.welcome-hero');
        messagesContainer.innerHTML = '';
        if (hero) messagesContainer.appendChild(hero);
        const res = await apiFetch(`/api/history/${currentThreadId}`);
        if (!res.ok) return;
        const data = await res.json();
        (data.messages || []).forEach((m) => appendMessage(m.role, m.text, m.tool_trace || []));
    }

    function openProfileModal() {
        modalCard.innerHTML = `
            <h3>📍 Delivery &amp; Dietary Profile</h3>
            <div class="form-field"><label>Name</label><input id="prof-name" value="${escapeHtml(currentUser.name)}"></div>
            <div class="form-field"><label>City</label>
                <select id="prof-city">${CITIES.map(c => `<option ${c === currentUser.city ? 'selected' : ''}>${c}</option>`).join('')}</select>
            </div>
            <div class="form-field"><label>Delivery Address</label><input id="prof-addr" value="${escapeHtml(currentUser.address)}"></div>
            <div class="form-field"><label>Diet Preference</label>
                <select id="prof-diet">
                    ${['veg', 'jain', 'eggetarian', 'nonveg'].map(d => `<option value="${d}" ${d === currentUser.diet ? 'selected' : ''}>${d}</option>`).join('')}
                </select>
            </div>
            <div class="form-field"><label>Default Budget (₹)</label><input id="prof-budget" type="number" value="${currentUser.budget}"></div>
            <div class="form-field"><label>Allergens (Blocked in Code)</label>
                <div class="allergen-grid">
                    ${ALL_ALLERGENS.map(a => `<label class="allergen-check"><input type="checkbox" value="${a}" ${(currentUser.allergens || []).includes(a) ? 'checked' : ''}>${a}</label>`).join('')}
                </div>
            </div>
            <div class="modal-actions">
                <button class="secondary-btn" id="modal-close">Cancel</button>
                <button class="twiggy-primary-btn" id="modal-save">Save Profile</button>
            </div>
        `;
        modalOverlay.classList.remove('hidden');
        document.getElementById('modal-close').onclick = () => modalOverlay.classList.add('hidden');
        document.getElementById('modal-save').onclick = async () => {
            const allergens = Array.from(modalCard.querySelectorAll('input[type="checkbox"]:checked')).map(x => x.value);
            const res = await apiFetch('/api/profile', {
                method: 'PUT',
                body: JSON.stringify({
                    name: document.getElementById('prof-name').value,
                    city: document.getElementById('prof-city').value,
                    address: document.getElementById('prof-addr').value,
                    diet: document.getElementById('prof-diet').value,
                    budget: parseFloat(document.getElementById('prof-budget').value) || 500,
                    allergens,
                }),
            });
            if (res.ok) {
                const d = await res.json();
                currentUser = d.user;
                renderProfile();
                loadTopRestaurants();
                modalOverlay.classList.add('hidden');
            }
        };
    }

    function openAuthModal() {
        modalCard.innerHTML = `
            <h3>🔐 Sign In or Create Twiggy Account</h3>
            <div class="form-field"><label>Name (for sign up)</label><input id="auth-name" placeholder="Priya Nair"></div>
            <div class="form-field"><label>Email</label><input id="auth-email" placeholder="priya@example.com"></div>
            <div class="form-field"><label>Password</label><input id="auth-pass" type="password" placeholder="••••••"></div>
            <div class="form-field"><label>City</label>
                <select id="auth-city">${CITIES.map(c => `<option>${c}</option>`).join('')}</select>
            </div>
            <div class="form-field"><label>Diet</label>
                <select id="auth-diet"><option value="veg">veg</option><option value="jain">jain</option><option value="eggetarian">eggetarian</option><option value="nonveg">nonveg</option></select>
            </div>
            <div id="auth-err" style="color:#E43B4F;font-size:0.8rem;"></div>
            <div class="modal-actions">
                <button class="secondary-btn" id="auth-close">Cancel</button>
                <button class="secondary-btn" id="auth-login">Log In</button>
                <button class="twiggy-primary-btn" id="auth-signup">Sign Up</button>
            </div>
        `;
        modalOverlay.classList.remove('hidden');
        document.getElementById('auth-close').onclick = () => modalOverlay.classList.add('hidden');
        document.getElementById('auth-login').onclick = async () => {
            const res = await fetch('/api/auth/login', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    email: document.getElementById('auth-email').value,
                    password: document.getElementById('auth-pass').value,
                }),
            });
            const data = await res.json();
            if (!res.ok) {
                document.getElementById('auth-err').textContent = data.detail || 'Login failed';
                return;
            }
            authToken = data.token;
            currentUser = data.user;
            localStorage.setItem('twiggy_token', authToken);
            modalOverlay.classList.add('hidden');
            renderProfile();
            loadTopRestaurants();
            refreshCart();
            refreshOrders();
            connectOrderStream();
        };
        document.getElementById('auth-signup').onclick = async () => {
            const res = await fetch('/api/auth/signup', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    name: document.getElementById('auth-name').value || 'Foodie',
                    email: document.getElementById('auth-email').value,
                    password: document.getElementById('auth-pass').value,
                    city: document.getElementById('auth-city').value,
                    diet: document.getElementById('auth-diet').value,
                }),
            });
            const data = await res.json();
            if (!res.ok) {
                document.getElementById('auth-err').textContent = data.detail || 'Signup failed';
                return;
            }
            authToken = data.token;
            currentUser = data.user;
            localStorage.setItem('twiggy_token', authToken);
            modalOverlay.classList.add('hidden');
            renderProfile();
            loadTopRestaurants();
            refreshCart();
            refreshOrders();
            connectOrderStream();
        };
    }

    document.getElementById('ui-preview-order-btn').onclick = async () => {
        const res = await apiFetch('/api/orders/preview', { method: 'POST', body: JSON.stringify({}) });
        const preview = await res.json();
        if (!res.ok) {
            alert(preview.detail || 'Cannot preview order');
            return;
        }
        const highVal = preview.requires_high_value_confirmation;
        modalCard.innerHTML = `
            <h3>🧾 Order Preview</h3>
            <div class="cart-item-sub">Confirmation ID: <code>${escapeHtml(preview.confirmation_id)}</code></div>
            <div class="cart-item-sub">Deliver to: ${escapeHtml(preview.delivery_address)} · ETA ${preview.eta_minutes} mins</div>
            <div>${(preview.items || []).map(i => `<div class="bill-row"><span>${i.quantity}× ${escapeHtml(i.name)}</span><span>₹${i.line_total}</span></div>`).join('')}</div>
            <div class="bill-row total"><span>Total Payable</span><span>₹${preview.total}</span></div>
            ${highVal ? `<label class="allergen-check" style="border:1px solid #D97706;background:#FEF3C7;"><input type="checkbox" id="confirm-high-val"> Total exceeds ₹2,000. I explicitly confirm placing ₹${preview.total}.</label>` : ''}
            <div class="modal-actions">
                <button class="secondary-btn" id="prev-cancel">Cancel</button>
                <button class="twiggy-green-btn" id="prev-place">Confirm &amp; Place Order</button>
            </div>
        `;
        modalOverlay.classList.remove('hidden');
        document.getElementById('prev-cancel').onclick = () => modalOverlay.classList.add('hidden');
        document.getElementById('prev-place').onclick = async () => {
            const confirmHigh = highVal ? document.getElementById('confirm-high-val').checked : false;
            const pRes = await apiFetch('/api/orders/place', {
                method: 'POST',
                body: JSON.stringify({
                    confirmation_id: preview.confirmation_id,
                    confirm_high_value: confirmHigh,
                }),
            });
            const pData = await pRes.json();
            if (!pRes.ok) {
                alert(pData.detail || 'Could not place order');
                return;
            }
            modalOverlay.classList.add('hidden');
            appendSystemNotification(`✅ Order **${pData.order_id}** placed! Total ₹${pData.total} · ETA ${pData.eta_minutes} mins.`);
            refreshCart();
            refreshOrders();
        };
    };

    document.getElementById('clear-cart-btn').onclick = async () => {
        const res = await apiFetch('/api/cart', { method: 'DELETE' });
        if (res.ok) renderCart(await res.json());
    };
    document.getElementById('open-profile-btn').onclick = openProfileModal;
    document.getElementById('open-auth-btn').onclick = openAuthModal;
    document.getElementById('copy-mcp-token-btn').onclick = async () => {
        if (authToken) {
            await navigator.clipboard.writeText(authToken);
            alert('Your personal Assistant Key is copied! Paste it into Claude Desktop or Cursor to connect your Twiggy account.');
        }
    };
    newChatBtn.onclick = async () => {
        currentThreadId = 'thread_' + Math.random().toString(36).slice(2, 10);
        await refreshThreads();
        await loadHistory();
    };
    clearChatBtn.onclick = async () => {
        await apiFetch(`/api/history/${currentThreadId}`, { method: 'DELETE' });
        await loadHistory();
    };
    voiceTtsBtn.onclick = () => {
        voiceTtsEnabled = !voiceTtsEnabled;
        voiceTtsBtn.textContent = voiceTtsEnabled ? '🔊 Voice On' : '🔊 Voice Off';
        voiceTtsBtn.classList.toggle('voice-active', voiceTtsEnabled);
        if (voiceTtsEnabled) {
            speakText('Voice mode is now on. Tell me what you would like to eat.');
        } else if (activeAudio) {
            activeAudio.pause();
            activeAudio = null;
        }
    };

    const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (SpeechRec) {
        const rec = new SpeechRec();
        rec.lang = 'en-IN';
        rec.onstart = () => micBtn.classList.add('recording');
        rec.onend = () => micBtn.classList.remove('recording');
        rec.onresult = (e) => {
            const transcript = e.results[0][0].transcript;
            chatInput.value = transcript;
            sendMessage(transcript);
            chatInput.value = '';
        };
        micBtn.onclick = () => rec.start();
    }

    inputForm.addEventListener('submit', (e) => {
        e.preventDefault();
        const txt = chatInput.value.trim();
        if (!txt) return;
        chatInput.value = '';
        sendMessage(txt);
    });

    document.addEventListener('click', (e) => {
        const btn = e.target.closest('.quick-prompt-btn');
        if (btn) {
            const q = btn.getAttribute('data-query');
            if (q) sendMessage(q);
        }
    });

    (async () => {
        await ensureSession();
        renderProfile();
        await Promise.all([loadTopRestaurants(), refreshCart(), refreshOrders(), refreshThreads()]);
        connectOrderStream();
    })();
});
