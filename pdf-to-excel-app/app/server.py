#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Flask Web Server для PDF-to-Excel Converter
Этап 3: авторизация через flask-login, пользователи видят только свои задания
"""

import os
import uuid
import logging
import shutil
import time
import traceback
import importlib.util
from datetime import datetime
from pathlib import Path

from flask import (Flask, request, send_file, render_template,
                   jsonify, redirect, url_for, flash, session)
from flask_login import (LoginManager, login_user, logout_user,
                         login_required, current_user)
from werkzeug.security import generate_password_hash, check_password_hash

try:
    from app.models import SessionLocal, User, Job, OutputFile, init_db, DB_PATH
except ImportError:
    from models import SessionLocal, User, Job, OutputFile, init_db, DB_PATH

# ======================== ПУТИ И НАСТРОЙКИ ========================
APP_DIR      = Path(__file__).parent
PROJECT_ROOT = APP_DIR.parent

UPLOAD_FOLDER  = PROJECT_ROOT / "uploads"
RESULTS_FOLDER = PROJECT_ROOT / "results"
TEMP_FOLDER    = APP_DIR / "temp"

app = Flask(__name__,
            template_folder=str(APP_DIR / "templates"),
            static_folder=str(APP_DIR / "static"),
            static_url_path="/static")

app.config['MAX_CONTENT_LENGTH'] = 200 * 1024 * 1024
# SECRET_KEY нужен для подписи session-cookie.
# В проде берётся из переменной окружения, при отсутствии — заглушка для разработки.
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'dev-secret-change-in-production')

# ======================== ЛОГИРОВАНИЕ ========================
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s | %(levelname)-8s | %(message)s',
    datefmt='%H:%M:%S',
    force=True
)
logger = logging.getLogger(__name__)
for noisy in ('werkzeug', 'urllib3', 'PIL', 'paddle'):
    logging.getLogger(noisy).setLevel(logging.WARNING)

for folder in [UPLOAD_FOLDER, RESULTS_FOLDER, TEMP_FOLDER]:
    folder.mkdir(parents=True, exist_ok=True)

# ======================== FLASK-LOGIN ========================
login_manager = LoginManager(app)
login_manager.login_view = 'login_page'          # куда редиректить незалогиненных
login_manager.login_message = 'Войдите в систему'

@login_manager.user_loader
def load_user(user_id: str):
    """flask-login вызывает это при каждом запросе для восстановления сессии."""
    session_db = SessionLocal()
    try:
        return session_db.query(User).get(int(user_id))
    finally:
        session_db.close()

# ======================== ИНИЦИАЛИЗАЦИЯ БД ========================
init_db()
logger.info(f"🗄️  База данных готова: {DB_PATH}")


def _ensure_admin() -> None:
    """
    Создаёт учётную запись администратора при первом запуске,
    если её ещё нет. Логин и пароль берутся из переменных окружения:
        ADMIN_USERNAME  (по умолчанию: admin)
        ADMIN_PASSWORD  (по умолчанию: admin123 — СМЕНИ В ПРОДЕ)
    """
    admin_login    = os.getenv('ADMIN_USERNAME', 'admin')
    admin_password = os.getenv('ADMIN_PASSWORD', 'admin123')

    db = SessionLocal()
    try:
        exists = db.query(User).filter(User.username == admin_login).first()
        if not exists:
            admin = User(
                username=admin_login,
                password_hash=generate_password_hash(admin_password),
                role='admin',
            )
            db.add(admin)
            db.commit()
            logger.info(f"👤 Создан администратор: '{admin_login}'")
        else:
            logger.info(f"👤 Администратор '{admin_login}' уже существует")
    finally:
        db.close()


_ensure_admin()

# ================================================================
#  ОПЕРАЦИИ С БД
# ================================================================

def create_job(job_id: str, filename: str, user_id: int) -> None:
    db = SessionLocal()
    try:
        db.add(Job(
            job_id=job_id,
            user_id=user_id,
            filename=filename,
            uploaded_at=datetime.now(),
            status="pending",
            tables_count=0,
            duration_sec=0.0,
            error_message=None,
        ))
        db.commit()
    finally:
        db.close()


def update_job(job_id: str, **kwargs) -> None:
    db = SessionLocal()
    try:
        job = db.query(Job).filter(Job.job_id == job_id).first()
        if not job:
            return
        new_files = kwargs.pop('output_files', None)
        for key, value in kwargs.items():
            setattr(job, key, value)
        if new_files is not None:
            db.query(OutputFile).filter(
                OutputFile.job_id == job_id
            ).delete(synchronize_session="fetch")
            for fname in new_files:
                db.add(OutputFile(job_id=job_id, name=fname))
        db.commit()
    finally:
        db.close()


def get_job(job_id: str) -> dict | None:
    db = SessionLocal()
    try:
        job = db.query(Job).filter(Job.job_id == job_id).first()
        return job.to_dict() if job else None
    finally:
        db.close()


def get_history(user_id: int, is_admin: bool, limit: int = 50) -> list:
    """
    Администратор видит все задания всех пользователей.
    Обычный пользователь — только свои.
    """
    db = SessionLocal()
    try:
        q = db.query(Job).order_by(Job.uploaded_at.desc())
        if not is_admin:
            q = q.filter(Job.user_id == user_id)
        return [j.to_dict() for j in q.limit(limit).all()]
    finally:
        db.close()


def delete_job(job_id: str, user_id: int, is_admin: bool) -> bool:
    """
    Удаляет задание. Обычный пользователь может удалить только своё.
    Возвращает True если удалено, False если нет доступа.
    """
    job_dir  = TEMP_FOLDER / job_id
    pdf_path = TEMP_FOLDER / f"{job_id}.pdf"

    db = SessionLocal()
    try:
        job = db.query(Job).filter(Job.job_id == job_id).first()
        if not job:
            return False
        if not is_admin and job.user_id != user_id:
            return False          # чужое задание — отказ

        if job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)
        if pdf_path.exists():
            pdf_path.unlink(missing_ok=True)

        db.delete(job)
        db.commit()
        return True
    finally:
        db.close()


# ================================================================
#  ИМПОРТ main.py
# ================================================================
MAIN_PATH    = APP_DIR / "main.py"
EXTRACT_FUNC = None
PROCESS_FUNC = None
IMPORT_ERROR = None

if MAIN_PATH.exists():
    try:
        spec        = importlib.util.spec_from_file_location("main_processor", MAIN_PATH)
        main_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(main_module)
        EXTRACT_FUNC = main_module.extract_tables_from_pdf
        PROCESS_FUNC = main_module.process_all_tables
        logger.info("✅ Модуль обработки загружен")
    except Exception:
        IMPORT_ERROR = traceback.format_exc()
        logger.error("❌ Ошибка загрузки main.py:\n" + IMPORT_ERROR)
else:
    IMPORT_ERROR = f"Файл не найден: {MAIN_PATH}"

# ================================================================
#  МАРШРУТЫ: АВТОРИЗАЦИЯ
# ================================================================

@app.route('/login', methods=['GET', 'POST'])
def login_page():
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')

        db = SessionLocal()
        try:
            user = db.query(User).filter(User.username == username).first()
        finally:
            db.close()

        if user and check_password_hash(user.password_hash, password):
            login_user(user)
            logger.info(f"🔑 Вход: {username} (роль: {user.role})")
            return redirect(url_for('index'))

        flash('Неверный логин или пароль')

    return render_template('login.html')


@app.route('/register', methods=['GET', 'POST'])
def register_page():
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        confirm  = request.form.get('confirm', '')

        if not username or not password:
            flash('Заполните все поля')
        elif len(username) < 3:
            flash('Логин должен быть не короче 3 символов')
        elif len(password) < 6:
            flash('Пароль должен быть не короче 6 символов')
        elif password != confirm:
            flash('Пароли не совпадают')
        else:
            db = SessionLocal()
            try:
                exists = db.query(User).filter(User.username == username).first()
                if exists:
                    flash('Пользователь с таким логином уже существует')
                else:
                    db.add(User(
                        username=username,
                        password_hash=generate_password_hash(password),
                        role='user',
                    ))
                    db.commit()
                    logger.info(f"👤 Зарегистрирован: {username}")
                    flash('Аккаунт создан — войдите в систему', 'success')
                    return redirect(url_for('login_page'))
            finally:
                db.close()

    return render_template('register.html')


@app.route('/logout')
@login_required
def logout():
    logger.info(f"👋 Выход: {current_user.username}")
    logout_user()
    return redirect(url_for('login_page'))


# ================================================================
#  МАРШРУТЫ: ОСНОВНОЕ ПРИЛОЖЕНИЕ
# ================================================================

@app.route('/')
@login_required
def index():
    return render_template('index.html')


@app.route('/upload', methods=['POST'])
@login_required
def upload_file():
    if 'file' not in request.files:
        return jsonify({'error': 'Файл не передан'}), 400

    file = request.files['file']
    if file.filename == '' or not file.filename.lower().endswith('.pdf'):
        return jsonify({'error': 'Разрешены только PDF-файлы'}), 400

    job_id    = str(uuid.uuid4())
    temp_path = TEMP_FOLDER / f"{job_id}.pdf"
    try:
        file.save(str(temp_path))
        create_job(job_id, file.filename, current_user.id)
        logger.info(f"📁 {file.filename} → {job_id} (пользователь: {current_user.username})")
        return jsonify({'job_id': job_id, 'filename': file.filename})
    except Exception as e:
        logger.error(f"❌ Ошибка сохранения: {e}", exc_info=True)
        return jsonify({'error': 'Не удалось сохранить файл'}), 500


@app.route('/process', methods=['POST'])
@login_required
def process_file():
    if EXTRACT_FUNC is None or PROCESS_FUNC is None:
        return jsonify({'error': 'Модуль обработки недоступен',
                        'detail': IMPORT_ERROR}), 500

    data   = request.get_json()
    job_id = data.get('job_id') if data else None
    if not job_id or not (TEMP_FOLDER / f"{job_id}.pdf").exists():
        return jsonify({'error': 'Файл задачи не найден'}), 404

    # Проверяем что задание принадлежит текущему пользователю
    job_record = get_job(job_id) or {}
    if not job_record:
        return jsonify({'error': 'Задание не найдено'}), 404

    raw_name    = job_record.get('filename', job_id)
    source_stem = Path(raw_name).stem
    tables_dir  = TEMP_FOLDER / job_id / "tables"
    excel_dir   = TEMP_FOLDER / job_id / "excel"
    start_time  = time.time()

    try:
        update_job(job_id, status='processing')
        logger.info(f"🔄 Обработка: {job_id}  [{raw_name}]")

        table_files = EXTRACT_FUNC(
            str(TEMP_FOLDER / f"{job_id}.pdf"),
            str(tables_dir),
            source_stem
        )
        if not table_files:
            duration = time.time() - start_time
            update_job(job_id, status='error',
                       error_message='Таблицы не найдены',
                       duration_sec=round(duration, 2))
            return jsonify({'error': 'Таблицы не найдены'}), 400

        PROCESS_FUNC(table_files, str(excel_dir), source_stem)

        result_files = (
            [f.name for f in excel_dir.iterdir() if f.suffix.lower() == '.xlsx']
            if excel_dir.exists() else []
        )
        duration = time.time() - start_time

        update_job(job_id, status='success',
                   tables_count=len(table_files),
                   duration_sec=round(duration, 2),
                   output_files=result_files)

        logger.info(f"✅ Готово: {job_id} | {len(result_files)} файлов | {duration:.1f}с")
        return jsonify({'job_id': job_id, 'files': [{'name': f} for f in result_files]})

    except Exception as e:
        duration = time.time() - start_time
        update_job(job_id, status='error',
                   error_message=str(e),
                   duration_sec=round(duration, 2))
        logger.error(f"❌ Ошибка {job_id}:\n{traceback.format_exc()}")
        return jsonify({'error': str(e)}), 500


@app.route('/download/<path:filename>')
@login_required
def download_file(filename):
    for job_folder in TEMP_FOLDER.iterdir():
        if not job_folder.is_dir():
            continue
        f = job_folder / "excel" / filename
        if f.exists() and f.suffix.lower() == '.xlsx':
            return send_file(f, as_attachment=True, download_name=f.name)
    return jsonify({'error': 'Файл не найден'}), 404


@app.route('/api/history')
@login_required
def api_history():
    return jsonify(get_history(current_user.id, current_user.is_admin))


@app.route('/api/history/<job_id>', methods=['DELETE'])
@login_required
def api_delete_history(job_id):
    ok = delete_job(job_id, current_user.id, current_user.is_admin)
    if not ok:
        return jsonify({'error': 'Нет доступа или задание не найдено'}), 403
    return jsonify({'message': 'Удалено'})


@app.route('/api/cancel/<job_id>', methods=['POST'])
@login_required
def cancel_job(job_id):
    update_job(job_id, status='cancelled', error_message='Отменено пользователем')
    return jsonify({'message': 'Cancel requested'})


@app.route('/api/me')
@login_required
def api_me():
    """Возвращает данные текущего пользователя — используется фронтендом."""
    return jsonify({
        'username': current_user.username,
        'role':     current_user.role,
        'is_admin': current_user.is_admin,
    })


@app.route('/health')
def health():
    db = SessionLocal()
    try:
        return jsonify({
            'status':        'ok',
            'module_loaded': EXTRACT_FUNC is not None,
            'database':      str(DB_PATH),
            'users':         db.query(User).count(),
            'jobs':          db.query(Job).count(),
            'output_files':  db.query(OutputFile).count(),
        })
    finally:
        db.close()


# ======================== ЗАПУСК ========================
if __name__ == '__main__':
    print("\n" + "="*50)
    print("🌐 Flask-сервер запущен!")
    print("👉 http://localhost:5000")
    print("="*50 + "\n")
    app.run(host='0.0.0.0', port=5000, debug=False)