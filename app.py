from flask import (Flask, render_template, request, redirect, url_for, flash,
                   session, send_from_directory, make_response, abort)
from postgrest import SyncPostgrestClient
import os
import re
import time
import hmac
import secrets
import requests
import markdown
import bleach
from datetime import datetime
from xml.etree.ElementTree import Element, SubElement, tostring

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo('Europe/Madrid')
except Exception:
    TZ = None  # если часовой пояс недоступен, время будет по серверу

app = Flask(__name__)

# --- Секреты берутся из переменных окружения Render ---
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY') or secrets.token_hex(32)

ADMIN_USERNAME = os.environ.get('ADMIN_USERNAME', 'admin')
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD')  # если не задан, вход в админку закрыт
WEATHER_API_KEY = os.environ.get('WEATHER_API_KEY')

# --- Supabase ---
SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://cjxiwdkxrmjndnjmoftc.supabase.co")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "sb_publishable_NOECPXgqO0Q7IeqUf650bw_IjbWeAYB")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")

read_client = SyncPostgrestClient(f"{SUPABASE_URL}/rest/v1", headers={
    "apikey": SUPABASE_ANON_KEY,
    "Authorization": f"Bearer {SUPABASE_ANON_KEY}"
})

if SUPABASE_SERVICE_ROLE_KEY:
    write_client = SyncPostgrestClient(f"{SUPABASE_URL}/rest/v1", headers={
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}"
    })
else:
    print("ВНИМАНИЕ: SUPABASE_SERVICE_ROLE_KEY не задан, запись в базу может не работать")
    write_client = read_client

CATEGORIES = {'news', 'history', 'finance', 'sport'}

# --- Размеры картинок (в пикселях по ширине) ---
CARD_IMAGE_WIDTH = 800      # карточки на главной и в разделах
ARTICLE_IMAGE_WIDTH = 1200  # картинки в самой статье и превью для соцсетей

# --- Русские даты ---
RU_MONTHS = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
             'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря']
RU_WEEKDAYS = ['Понедельник', 'Вторник', 'Среда', 'Четверг', 'Пятница', 'Суббота', 'Воскресенье']

def now_local():
    return datetime.now(TZ) if TZ else datetime.now()

def day_label(dt):
    """Подпись группы новостей: Сегодня, Вчера или дата."""
    today = now_local().date()
    d = dt.date()
    delta = (today - d).days
    if delta == 0:
        return 'Сегодня'
    if delta == 1:
        return 'Вчера'
    label = f"{d.day} {RU_MONTHS[d.month - 1]}"
    if d.year != today.year:
        label += f" {d.year}"
    return label

def group_posts(posts):
    """Главная новость отдельно, остальные новости группами по дням."""
    hero = posts[0] if posts and posts[0].get('is_pinned') else None
    rest = posts[1:] if hero else posts
    groups = []
    for p in rest:
        label = 'Закреплено' if p.get('is_pinned') else day_label(p['date_posted'])
        if groups and groups[-1]['label'] == label:
            groups[-1]['posts'].append(p)
        else:
            groups.append({'label': label, 'posts': [p]})
    return hero, groups

# --- Погода (с таймаутом и кэшем на 10 минут) ---
_weather_cache = {'time': 0, 'data': None}

def get_weather_data():
    if time.time() - _weather_cache['time'] < 600:
        return _weather_cache['data']
    if not WEATHER_API_KEY:
        return None
    try:
        url = (f"https://api.openweathermap.org/data/2.5/weather"
               f"?lat=39.47&lon=-0.37&appid={WEATHER_API_KEY}&units=metric&lang=ru")
        response = requests.get(url, timeout=3)
        response.raise_for_status()
        data = response.json()
        temperature = int(data['main']['temp'])
        description = data['weather'][0]['description'].capitalize()
        icon_url = 'https://storage.googleapis.com/radio-valensia-news-uploads/wether_icons/termom.png'
        weather_main = data['weather'][0]['main'].lower()
        if 'clear' in weather_main:
            icon_url = 'https://storage.googleapis.com/radio-valensia-news-uploads/wether_icons/sol.png'
        elif 'clouds' in weather_main:
            icon_url = 'https://storage.googleapis.com/radio-valensia-news-uploads/wether_icons/clo.png'
        elif 'rain' in weather_main or 'drizzle' in weather_main:
            icon_url = 'https://storage.googleapis.com/radio-valensia-news-uploads/wether_icons/rein.png'
        elif 'thunderstorm' in weather_main:
            icon_url = 'https://storage.googleapis.com/radio-valensia-news-uploads/wether_icons/storm.png'
        elif 'snow' in weather_main:
            icon_url = 'https://storage.googleapis.com/radio-valensia-news-uploads/wether_icons/snow.png'
        result = {'temperature': temperature, 'description': description, 'icon': icon_url}
    except Exception:
        result = _weather_cache['data']  # если API недоступен, показываем прошлые данные
    _weather_cache['time'] = time.time()
    _weather_cache['data'] = result
    return result

# --- Markdown: один фильтр, с очисткой HTML ---
MD_EXTENSIONS = [
    'markdown.extensions.extra',
    'markdown.extensions.nl2br',
    'markdown.extensions.sane_lists',
    'pymdownx.tasklist',
    'pymdownx.tilde',
]

ALLOWED_TAGS = [
    'p', 'br', 'hr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'strong', 'b', 'em', 'i', 'del', 'sub', 'code', 'pre', 'blockquote',
    'ul', 'ol', 'li', 'a', 'img', 'span', 'div',
    'table', 'thead', 'tbody', 'tr', 'th', 'td', 'input',
]
ALLOWED_ATTRS = {
    'a': ['href', 'title', 'target', 'rel'],
    'img': ['src', 'alt', 'title'],
    'input': ['type', 'checked', 'disabled'],
    '*': ['class'],
}

def render_markdown(text):
    html = markdown.markdown(text or '', extensions=MD_EXTENSIONS)
    return bleach.clean(html, tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRS, strip=True)

@app.template_filter('markdown')
def convert_markdown(text):
    return render_markdown(text)

@app.context_processor
def inject_globals():
    n = now_local()
    return {
        'datetime': datetime,
        'today_info': {'weekday': RU_WEEKDAYS[n.weekday()],
                       'date': f"{n.day} {RU_MONTHS[n.month - 1]}"},
    }

def strip_html_tags(text):
    clean = re.sub(r'<.*?>', '', text)
    return clean.replace('\n', ' ').strip()

def parse_date(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if TZ and dt.tzinfo:
        dt = dt.astimezone(TZ)   # время по Валенсии
    return dt

# --- Автоматическая оптимизация картинок Cloudinary ---
def optimize_image_url(url, width=CARD_IMAGE_WIDTH):
    """
    Для ссылок Cloudinary добавляет параметры сжатия и размера:
    c_limit,w_800,q_auto,f_auto. Остальные ссылки возвращает без изменений.
    """
    if not url:
        return url
    url = url.strip()
    marker = '/image/upload/'
    if 'res.cloudinary.com' not in url or marker not in url:
        return url

    head, tail = url.split(marker, 1)
    parts = tail.split('/')

    for i, part in enumerate(parts):
        if re.fullmatch(r'v\d+', part):
            parts = parts[i:]
            break
    else:
        while len(parts) > 1 and re.match(r'^[a-z]{1,3}_', parts[0]):
            parts = parts[1:]

    transform = f"c_limit,w_{width},q_auto,f_auto"
    return f"{head}{marker}{transform}/{'/'.join(parts)}"

# --- Верификация поисковиков ---
@app.route('/google57845417bd9a6989.html')
def google_verification():
    return send_from_directory(app.root_path, 'google57845417bd9a6989.html')

@app.route('/yandex_153d53007f9c0949.html')
def yandex_verification():
    return send_from_directory(app.root_path, 'yandex_153d53007f9c0949.html')

# --- robots.txt ---
@app.route('/robots.txt')
def robots():
    content = """User-agent: *
Allow: /
Disallow: /login
Disallow: /admin
Disallow: /admin/*
Sitemap: https://radio-valencia.onrender.com/sitemap.xml"""
    response = make_response(content)
    response.headers["Content-Type"] = "text/plain"
    return response

# --- sitemap.xml ---
@app.route('/sitemap.xml')
def sitemap():
    base_url = 'https://radio-valencia.onrender.com'
    today = datetime.now().strftime('%Y-%m-%d')

    static_urls = [f'{base_url}/', f'{base_url}/history', f'{base_url}/finance',
                   f'{base_url}/sport', f'{base_url}/contacts']

    entries = [(u, today) for u in static_urls]
    try:
        posts = read_client.from_('post').select('id,date_posted').execute().data
        for p in posts:
            entries.append((f'{base_url}/post/{p["id"]}', p['date_posted'][:10]))
    except Exception:
        pass

    urlset = Element('urlset', xmlns="http://www.sitemaps.org/schemas/sitemap/0.9")
    for url, lastmod_date in entries:
        url_elem = SubElement(urlset, 'url')
        SubElement(url_elem, 'loc').text = url
        SubElement(url_elem, 'lastmod').text = lastmod_date
        SubElement(url_elem, 'priority').text = (
            '1.0' if url == f'{base_url}/' else '0.8' if url in static_urls else '0.6')

    xml_data = b'<?xml version="1.0" encoding="UTF-8"?>\n' + tostring(urlset, encoding='utf-8')
    response = make_response(xml_data)
    response.headers["Content-Type"] = "application/xml"
    return response

# --- Получение постов с пагинацией ---
def get_posts(category, page=1, per_page=6):
    pinned = read_client.from_('post').select("*").eq('category', category).eq('is_pinned', True).order('date_posted', desc=True).execute().data
    normal = read_client.from_('post').select("*").eq('category', category).eq('is_pinned', False).order('date_posted', desc=True).execute().data

    all_posts = pinned + normal
    total = len(all_posts)
    total_pages = (total + per_page - 1) // per_page if total else 1

    start = (page - 1) * per_page
    end = start + per_page

    if page == 1:
        posts = pinned + normal[0: per_page - len(pinned)]
    else:
        adjusted_start = start - len(pinned)
        adjusted_end = end - len(pinned)
        posts = normal[adjusted_start: adjusted_end]

    for post in posts:
        post['date_posted'] = parse_date(post['date_posted'])
        main_img = read_client.from_('image').select("url").eq('post_id', post['id']).order('is_main', desc=True).order('id', desc=False).limit(1).execute().data
        post['main_image_url'] = optimize_image_url(main_img[0]['url'], CARD_IMAGE_WIDTH) if main_img else ''

    return posts, total_pages, page

def pagination_info(total_pages, current_page):
    return {'pages': total_pages, 'page': current_page,
            'has_prev': current_page > 1, 'has_next': current_page < total_pages,
            'prev_num': current_page - 1, 'next_num': current_page + 1}

# --- Разделы сайта ---
@app.route("/")
@app.route("/page/<int:page>")
def home(page=1):
    posts, total_pages, current_page = get_posts('news', page)
    hero, groups = group_posts(posts)
    return render_template('home.html', posts=posts, hero=hero, groups=groups,
                           weather=get_weather_data(),
                           pagination=pagination_info(total_pages, current_page),
                           current_section='home',
                           title='Главная — RADIO VALENCIA',
                           description='Свежие новости Валенсии: история, финансы, спорт, культура',
                           og_title='Главная — RADIO VALENCIA',
                           og_description='Последние новости и статьи из Валенсии')

@app.route("/history")
@app.route("/history/page/<int:page>")
def history(page=1):
    posts, total_pages, current_page = get_posts('history', page)
    return render_template('history.html', posts=posts, weather=get_weather_data(),
                           pagination=pagination_info(total_pages, current_page),
                           current_section='history',
                           title='История Валенсии — RADIO VALENCIA',
                           description='Исторические события, факты и личности Валенсии',
                           og_title='История Валенсии',
                           og_description='Исторические события и факты о Валенсии')

@app.route("/finance")
@app.route("/finance/page/<int:page>")
def finance(page=1):
    posts, total_pages, current_page = get_posts('finance', page)
    return render_template('finance.html', posts=posts, weather=get_weather_data(),
                           pagination=pagination_info(total_pages, current_page),
                           current_section='finance',
                           title='Финансы Валенсии — RADIO VALENCIA',
                           description='Финансовые новости, экономика и бизнес Валенсии',
                           og_title='Финансы Валенсии',
                           og_description='Финансовые новости и аналитика региона')

@app.route("/sport")
@app.route("/sport/page/<int:page>")
def sport(page=1):
    posts, total_pages, current_page = get_posts('sport', page)
    return render_template('sport.html', posts=posts, weather=get_weather_data(),
                           pagination=pagination_info(total_pages, current_page),
                           current_section='sport',
                           title='Спорт Валенсии — RADIO VALENCIA',
                           description='Спортивные события, матчи и достижения Валенсии',
                           og_title='Спорт Валенсии',
                           og_description='Спортивные новости и результаты')

@app.route("/contacts")
def contacts():
    return render_template('contacts.html', current_section='contacts', weather=get_weather_data(),
                           title='Контакты — RADIO VALENCIA',
                           description='Связаться с редакцией RADIO VALENCIA',
                           og_title='Контакты',
                           og_description='Контактная информация и обратная связь')

# --- Страница статьи ---
@app.route("/post/<int:post_id>")
def post(post_id):
    rows = read_client.from_('post').select("*").eq('id', post_id).limit(1).execute().data
    if not rows:
        abort(404)
    post_data = rows[0]

    try:
        write_client.from_('post').update({'views': (post_data.get('views') or 0) + 1}).eq('id', post_id).execute()
    except Exception:
        pass

    images_data = read_client.from_('image').select("url").eq('post_id', post_id).order('is_main', desc=True).order('id', desc=False).execute().data
    for img in images_data:
        img['url'] = optimize_image_url(img['url'], ARTICLE_IMAGE_WIDTH)
    post_data['images'] = images_data
    post_data['main_image_url'] = images_data[0]['url'] if images_data else ''

    comments = read_client.from_('comment').select("*").eq('post_id', post_id).order('date_posted').execute().data
    post_data['comments'] = comments

    post_data['date_posted'] = parse_date(post_data['date_posted'])
    for comment in post_data['comments']:
        comment['date_posted'] = parse_date(comment['date_posted'])

    clean_text = strip_html_tags(render_markdown(post_data['content']))
    description = clean_text[:155] + '...' if len(clean_text) > 155 else clean_text
    og_description = clean_text[:195] + '...' if len(clean_text) > 195 else clean_text

    return render_template('post.html', post=post_data, weather=get_weather_data(),
                           current_section=post_data['category'],
                           title=f"{post_data['title']} — RADIO VALENCIA",
                           description=description,
                           og_title=post_data['title'],
                           og_description=og_description,
                           og_type='article',
                           share_image=post_data['main_image_url'] or None)

@app.errorhandler(404)
def page_not_found(e):
    flash('Страница не найдена', 'danger')
    return redirect(url_for('home'))

# --- Админка ---
def is_admin():
    return bool(session.get('logged_in'))

@app.route("/login", methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username', '')
        password = request.form.get('password', '')
        ok = (ADMIN_PASSWORD
              and hmac.compare_digest(username, ADMIN_USERNAME)
              and hmac.compare_digest(password, ADMIN_PASSWORD))
        if ok:
            session['logged_in'] = True
            flash('Вход выполнен', 'success')
            return redirect(url_for('admin_dashboard'))
        flash('Неверный логин или пароль', 'danger')
    return render_template('login.html')

@app.route("/logout")
def logout():
    session.pop('logged_in', None)
    flash('Вы вышли', 'info')
    return redirect(url_for('home'))

@app.route("/admin")
def admin_dashboard():
    if not is_admin():
        return redirect(url_for('login'))
    all_posts = read_client.from_('post').select("*").order('date_posted', desc=True).execute().data
    for p in all_posts:
        p['date_posted'] = parse_date(p['date_posted'])
    return render_template('admin.html', posts=all_posts)

def read_post_form():
    category = request.form.get('category', 'news')
    if category not in CATEGORIES:
        category = 'news'
    return {
        'title': request.form.get('title', '').strip(),
        'content': request.form.get('content', ''),
        'is_pinned': request.form.get('is_pinned') == 'on',
        'category': category,
    }

@app.route("/admin/new", methods=['GET', 'POST'])
def new_post():
    if not is_admin():
        return redirect(url_for('login'))
    if request.method == 'POST':
        data = read_post_form()
        if not data['title'] or not data['content'].strip():
            flash('Заполните заголовок и текст новости', 'danger')
            return render_template('create_post.html')
        created = write_client.from_('post').insert(data).execute().data[0]

        urls = [u.strip() for u in request.form.get('image_urls', '').split('\n') if u.strip()]
        for i, url in enumerate(urls):
            write_client.from_('image').insert({'post_id': created['id'], 'url': url, 'is_main': i == 0}).execute()

        flash('Новость создана', 'success')
        return redirect(url_for('admin_dashboard'))
    return render_template('create_post.html')

@app.route("/admin/edit/<int:post_id>", methods=['GET', 'POST'])
def edit_post(post_id):
    if not is_admin():
        return redirect(url_for('login'))
    rows = read_client.from_('post').select("*").eq('id', post_id).limit(1).execute().data
    if not rows:
        abort(404)
    post_data = rows[0]

    current_urls = '\n'.join([img['url'] for img in read_client.from_('image').select("url").eq('post_id', post_id).order('is_main', desc=True).order('id', desc=False).execute().data])

    if request.method == 'POST':
        data = read_post_form()
        write_client.from_('post').update(data).eq('id', post_id).execute()

        write_client.from_('image').delete().eq('post_id', post_id).execute()
        urls = [u.strip() for u in request.form.get('image_urls', '').split('\n') if u.strip()]
        for i, url in enumerate(urls):
            write_client.from_('image').insert({'post_id': post_id, 'url': url, 'is_main': i == 0}).execute()

        flash('Новость обновлена', 'success')
        return redirect(url_for('admin_dashboard'))
    return render_template('edit_post.html', post=post_data, current_urls=current_urls)

@app.route("/admin/delete/<int:post_id>", methods=['POST'])
def delete_post(post_id):
    if not is_admin():
        return redirect(url_for('login'))
    write_client.from_('post').delete().eq('id', post_id).execute()
    flash('Новость удалена', 'warning')
    return redirect(url_for('admin_dashboard'))

# --- Комментарии и реакции ---
@app.route("/post/<int:post_id>/comment", methods=['POST'])
def add_comment(post_id):
    username = request.form.get('username', '').strip()[:50]
    content = request.form.get('content', '').strip()[:2000]
    if username and content:
        write_client.from_('comment').insert({'post_id': post_id, 'username': username, 'content': content}).execute()
        flash('Комментарий добавлен', 'success')
    return redirect(url_for('post', post_id=post_id) + '#comments')

@app.route("/post/<int:post_id>/react/<reaction_type>", methods=['POST'])
def react(post_id, reaction_type):
    column_map = {'like': 'likes', 'dislike': 'dislikes'}
    col = column_map.get(reaction_type)
    if not col:
        flash('Неверный тип реакции', 'danger')
        return redirect(url_for('post', post_id=post_id))

    rows = read_client.from_('post').select(col).eq('id', post_id).limit(1).execute().data
    if not rows:
        abort(404)
    current = rows[0][col] or 0
    write_client.from_('post').update({col: current + 1}).eq('id', post_id).execute()
    flash('Реакция учтена', 'success')
    return redirect(url_for('post', post_id=post_id))

if __name__ == '__main__':
    app.run(debug=os.environ.get('FLASK_DEBUG') == '1')
