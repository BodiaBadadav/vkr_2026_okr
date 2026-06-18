console.log("app.js v11 loaded");

let currentRequestController = null;

document.addEventListener('DOMContentLoaded', () => {
    const form = document.getElementById('uploadForm');
    const fileInput = document.getElementById('fileInput');
    const fileInfo = document.getElementById('fileInfo');
    const fileName = document.getElementById('fileName');
    const clearFile = document.getElementById('clearFile');
    const submitBtn = document.getElementById('submitBtn');
    const stopBtn = document.getElementById('stopBtn');
    const loader = document.getElementById('loader');
    const status = document.getElementById('status');
    const results = document.getElementById('results');
    const resultsList = document.getElementById('resultsList');
    const historyList = document.getElementById('historyList');
    const emptyHistory = document.getElementById('emptyHistory');
    const clearHistoryBtn = document.getElementById('clearHistory');
    const navLinks = document.querySelectorAll('.nav-link');
    const tabContents = document.querySelectorAll('.tab-content');

    // ===== TABS =====
    navLinks.forEach(link => {
        link.addEventListener('click', e => {
            e.preventDefault();
            const tab = link.dataset.tab;
            if (!tab) return;
            navLinks.forEach(l => l.classList.remove('active'));
            tabContents.forEach(t => t.classList.remove('active'));
            link.classList.add('active');
            const targetTab = document.getElementById(`tab-${tab}`);
            if (targetTab) targetTab.classList.add('active');
            if (tab === 'history') loadHistory();
        });
    });

    // ===== DRAG & DROP & FILE =====
    const uploadArea = document.querySelector('.upload-area');
    ['dragenter', 'dragover', 'dragleave', 'drop'].forEach(ev => 
        uploadArea.addEventListener(ev, e => { e.preventDefault(); e.stopPropagation(); }, false)
    );
    ['dragenter', 'dragover'].forEach(ev => 
        uploadArea.addEventListener(ev, () => uploadArea.classList.add('dragover'), false)
    );
    ['dragleave', 'drop'].forEach(ev => 
        uploadArea.addEventListener(ev, () => uploadArea.classList.remove('dragover'), false)
    );
    uploadArea.addEventListener('drop', e => {
        if (e.dataTransfer.files.length) { fileInput.files = e.dataTransfer.files; updateFileInfo(e.dataTransfer.files[0]); }
    }, false);
    fileInput.addEventListener('change', e => { if (e.target.files.length) updateFileInfo(e.target.files[0]); });

    function updateFileInfo(file) {
        fileName.textContent = file.name;
        fileInfo.classList.remove('hidden');
        uploadArea.querySelector('.upload-text strong').textContent = file.name;
    }
    clearFile.addEventListener('click', () => {
        fileInput.value = '';
        fileInfo.classList.add('hidden');
        uploadArea.querySelector('.upload-text strong').textContent = 'Нажмите или перетащите PDF-файл';
    });

    // ===== КНОПКА "СТОП" =====
    stopBtn.addEventListener('click', () => {
        console.log('🛑 User clicked STOP');
        if (currentRequestController) currentRequestController.abort();
        resetUI();
        showStatus('⛔ Обработка прервана пользователем', 'error');
    });

    function resetUI() {
        // Возвращаем кнопки в исходное состояние
        submitBtn.classList.remove('hidden');
        submitBtn.querySelector('.btn-text').classList.remove('hidden');
        submitBtn.querySelector('.btn-loader').classList.add('hidden');
        submitBtn.disabled = false;
        
        stopBtn.classList.add('hidden');
        loader.classList.add('hidden');
        
        // Очищаем форму для нового файла
        form.reset();
        fileInfo.classList.add('hidden');
        uploadArea.querySelector('.upload-text strong').textContent = 'Нажмите или перетащите PDF-файл';
    }

    // ===== ОТПРАВКА ФОРМЫ =====
    form.addEventListener('submit', async e => {
        e.preventDefault();
        const file = fileInput.files[0];
        if (!file || file.type !== 'application/pdf') { 
            showStatus('Выберите PDF-файл', 'error'); 
            return; 
        }

        // UI: Показываем процесс
        submitBtn.classList.add('hidden');
        stopBtn.classList.remove('hidden');
        loader.classList.remove('hidden');
        status.classList.add('hidden');
        results.classList.add('hidden');
        
        showStatus('Загрузка файла на сервер...', 'processing');
        
        currentRequestController = new AbortController();
        const signal = currentRequestController.signal;

        try {
            const fd = new FormData(); fd.append('file', file);
            const up = await fetch('/upload', { method: 'POST', body: fd, signal });
            if (!up.ok) throw new Error((await up.json()).error || 'Ошибка загрузки');
            const upData = await up.json();

            showStatus('Распознавание таблиц... (может занять время)', 'processing');
            
            const pr = await fetch('/process', { 
                method: 'POST', 
                headers: {'Content-Type':'application/json'}, 
                body: JSON.stringify({job_id: upData.job_id}), 
                signal 
            });
            
            if (!pr.ok) throw new Error((await pr.json()).error || 'Ошибка обработки');
            const prData = await pr.json();

            showStatus('✅ Успешно завершено!', 'success');
            
            if (prData.files?.length) {
                resultsList.innerHTML = prData.files.map(f => `
                    <div class="result-item">
                        <span class="file-name">
                            <img src="/static/img/table.svg" alt="Таблица" class="icon-sm">
                            ${escapeHtml(f.name)}
                        </span>
                        <a class="btn btn-secondary" href="/download/${encodeURIComponent(f.name)}" download>
                            <img src="/static/img/download.svg" alt="Скачать" class="icon-sm">
                            Скачать
                        </a>
                    </div>
                `).join('');
                results.classList.remove('hidden');
            }
            loadHistory();

        } catch (err) {
            // Если ошибка вызвана отменой — просто выходим, интерфейс уже сброшен
            if (err.name === 'AbortError') {
                console.log('🔄 Request aborted by user');
                return;
            }
            console.error('Processing error:', err);
            showStatus(`❌ Ошибка: ${err.message}`, 'error');
        } finally {
            // === ИСПРАВЛЕНИЕ: Сбрасываем UI после завершения (успех или ошибка) ===
            // Но НЕ если пользователь сам нажал "Стоп" (там resetUI() уже вызван)
            if (currentRequestController && currentRequestController.signal.aborted === false) {
                resetUI();
            }
            currentRequestController = null;
            // =================================================================
        }
    });

    // ===== HISTORY =====
    async function loadHistory() {
        try {
            const resp = await fetch('/api/history', { cache: 'no-store' });
            const data = await resp.json();
            renderHistory(data);
        } catch (err) { console.error('History fetch error:', err); }
    }

    function renderHistory(jobs) {
        historyList.innerHTML = '';
        if (!jobs || jobs.length === 0) {
            if (emptyHistory) emptyHistory.style.display = 'block';
            return;
        }
        if (emptyHistory) emptyHistory.style.display = 'none';

        jobs.forEach(job => {
            const dateStr = job.uploaded_at ? new Date(job.uploaded_at).toLocaleString('ru-RU') : '-';
            const files = Array.isArray(job.output_files) ? job.output_files : (job.output_files ? JSON.parse(job.output_files) : []);
            const firstFile = files[0] || '';
            
            const statusClass = job.status === 'success' ? 'success' : job.status === 'error' ? 'error' : 'processing';
            let statusText = 'Обработка';
            let statusIcon = 'processing.svg';
            if (job.status === 'success') { statusText = 'Готово'; statusIcon = 'success.svg'; }
            else if (job.status === 'error') { statusText = 'Ошибка'; statusIcon = 'error.svg'; }
            else if (job.status === 'cancelled') { statusText = 'Отменено'; statusIcon = 'error.svg'; }

            const tr = document.createElement('tr');
            tr.innerHTML = `
                <td><strong>${escapeHtml(job.filename || 'Без имени')}</strong></td>
                <td>${dateStr}</td>
                <td>
                    <span class="status-badge ${statusClass}">
                        <img src="/static/img/${statusIcon}" alt="${statusText}" class="icon-sm">
                        ${statusText}
                    </span>
                </td>
                <td>${job.tables_count || 0}</td>
                <td>${job.duration_sec ? job.duration_sec.toFixed(1) + 'с' : '-'}</td>
                <td class="actions">
                    ${job.status === 'success' && firstFile ? `
                        <button class="action-btn download" title="Скачать" onclick="window.location.href='/download/${encodeURIComponent(firstFile)}'">
                            <img src="/static/img/download.svg" alt="Скачать">
                        </button>
                    ` : ''}
                    <button class="action-btn delete" title="Удалить" data-id="${job.job_id}">
                        <img src="/static/img/trash.svg" alt="Удалить">
                    </button>
                </td>
            `;
            historyList.appendChild(tr);
        });

        document.querySelectorAll('.action-btn.delete').forEach(btn => {
            btn.addEventListener('click', async () => {
                if (!confirm('Удалить запись и файлы?')) return;
                await fetch(`/api/history/${btn.dataset.id}`, { method: 'DELETE', cache: 'no-store' });
                loadHistory();
            });
        });
    }

    if (clearHistoryBtn) {
        clearHistoryBtn.addEventListener('click', async () => {
            if (!confirm('Очистить всю историю?')) return;
            const jobs = await (await fetch('/api/history', { cache: 'no-store' })).json();
            for (const job of jobs) await fetch(`/api/history/${job.job_id}`, { method: 'DELETE', cache: 'no-store' });
            loadHistory();
        });
    }

    // ===== UTILS =====
    function showStatus(m, t) { status.textContent = m; status.className = `status-message ${t}`; status.classList.remove('hidden'); }
    function escapeHtml(t) { const d = document.createElement('div'); d.textContent = t; return d.innerHTML; }

    // ===== ТЕКУЩИЙ ПОЛЬЗОВАТЕЛЬ =====
    async function loadCurrentUser() {
        try {
            const resp = await fetch('/api/me', { cache: 'no-store' });
            if (!resp.ok) return;
            const data = await resp.json();
            const nameEl = document.getElementById('userNameDisplay');
            if (nameEl) {
                nameEl.textContent = data.username;
                // Администратор — бирюзовый цвет (класс is-admin)
                if (data.is_admin) nameEl.classList.add('is-admin');
            }
        } catch (err) {
            console.error('loadCurrentUser error:', err);
        }
    }
    loadCurrentUser();

    // ===== THEME =====
    const themeToggle = document.getElementById('themeToggle');
    const html = document.documentElement;
    function applyTheme(t) { html.setAttribute('data-theme', t); localStorage.setItem('theme', t); }
    applyTheme(localStorage.getItem('theme') || (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'));
    themeToggle.addEventListener('click', () => applyTheme(html.getAttribute('data-theme') === 'dark' ? 'light' : 'dark'));
});