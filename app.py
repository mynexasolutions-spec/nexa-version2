from flask import Flask, render_template, request, flash, redirect, url_for, Response, send_from_directory, abort, get_flashed_messages
from flask_mail import Message
from extensions import db, mail
from dotenv import load_dotenv
from flask_login import (
    LoginManager,
    UserMixin,
    current_user
)
from admin.routes import admin_bp
from models import BlogPost, Category, ContactLead, ensure_contact_leads_table
from location_pages import LOCATION_PAGES, SERVICES, LOCATIONS, EXTENDED_AREAS
import mimetypes
import os
import math
import re
import uuid
import gzip
from datetime import datetime, timedelta
from functools import wraps
from time import monotonic
from sqlalchemy.exc import ProgrammingError, OperationalError, SQLAlchemyError

load_dotenv()

# Some Windows dev machines have a broken/overridden registry MIME mapping
# for .js (and occasionally .css/.mjs), which makes Python's mimetypes module
# report the wrong Content-Type and causes browsers to refuse to execute the
# scripts under strict MIME checking. Register the correct types explicitly
# so static file serving doesn't depend on the OS's (possibly wrong) mapping.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")

app = Flask(__name__)


def is_production():
    return os.getenv("FLASK_ENV") == "production" or os.getenv("APP_ENV") == "production"


def env_flag(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


@app.template_global()
def static_url(filename):
    """url_for('static') with a cache-busting version so long-cached assets
    refresh when their content changes (see vercel.json / proxy Cache-Control)."""
    try:
        version = int(os.path.getmtime(os.path.join(app.static_folder, filename)))
    except OSError:
        version = 0
    return url_for("static", filename=filename, v=version)


secret_key = os.getenv("SECRET_KEY")
if is_production() and not secret_key:
    raise RuntimeError("SECRET_KEY must be set in production.")

database_url = os.getenv("DATABASE_URL")
app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
if database_url and not database_url.startswith("sqlite"):
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_pre_ping": True,
        "pool_recycle": int(os.getenv("SQLALCHEMY_POOL_RECYCLE", "280")),
        "pool_size": int(os.getenv("SQLALCHEMY_POOL_SIZE", "5")),
        "max_overflow": int(os.getenv("SQLALCHEMY_MAX_OVERFLOW", "5")),
    }
app.secret_key = secret_key or "dev-only-secret-key-change-before-production"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = env_flag("SESSION_COOKIE_SECURE", is_production())
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=8)
app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("MAX_CONTENT_LENGTH", str(10 * 1024 * 1024)))
app.config["MAX_FORM_MEMORY_SIZE"] = int(os.getenv("MAX_FORM_MEMORY_SIZE", str(1024 * 1024)))
app.config["MAX_FORM_PARTS"] = int(os.getenv("MAX_FORM_PARTS", "100"))

# The site's one true canonical domain. Used for canonical/OG/Twitter URLs,
# the sitemap, robots.txt, and JSON-LD — never derived from the incoming
# request's Host header, so it can't drift to www/non-www or a preview domain.
SITE_URL = os.getenv("SITE_URL", "https://nexa-solutions.in").rstrip("/")


@app.context_processor
def inject_canonical_url():
    def canonical_url():
        return SITE_URL + request.path

    return {
        "canonical_url": canonical_url,
        "SITE_URL": SITE_URL,
        "current_year": datetime.utcnow().year,
    }


def ttl_cache(seconds=60, maxsize=64):
    def decorator(func):
        cache = {}

        @wraps(func)
        def wrapper(*args, **kwargs):
            key = (args, tuple(sorted(kwargs.items())))
            now = monotonic()
            cached = cache.get(key)
            if cached and now - cached[0] < seconds:
                return cached[1]

            value = func(*args, **kwargs)
            if len(cache) >= maxsize:
                oldest_key = min(cache, key=lambda item: cache[item][0])
                cache.pop(oldest_key, None)
            cache[key] = (now, value)
            return value

        wrapper.cache_clear = cache.clear
        return wrapper

    return decorator

trusted_hosts = os.getenv("TRUSTED_HOSTS", "").strip()
if trusted_hosts:
    app.config["TRUSTED_HOSTS"] = [
        host.strip()
        for host in trusted_hosts.split(",")
        if host.strip()
    ]

# ================= MAIL CONFIG =================
app.config["MAIL_SERVER"] = os.getenv("MAIL_SERVER", "smtp.gmail.com")
app.config["MAIL_PORT"] = int(os.getenv("MAIL_PORT", "587"))
app.config["MAIL_USE_TLS"] = os.getenv("MAIL_USE_TLS", "True").lower() == "true"
app.config["MAIL_USE_SSL"] = os.getenv("MAIL_USE_SSL", "False").lower() == "true"
app.config["MAIL_USERNAME"] = os.getenv("MAIL_USERNAME")  
app.config["MAIL_PASSWORD"] = (os.getenv("MAIL_PASSWORD") or "").replace(" ", "")
app.config["MAIL_DEFAULT_SENDER"] = os.getenv("MAIL_USERNAME")  # Just the email, not tuple
mail.init_app(app)


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
    elif (
        request.method == "GET"
        and not request.path.startswith("/admin/")
        and not request.path.startswith("/blog/")
        and request.path not in {"/contact", "/newsletter/subscribe"}
    ):
        response.headers.setdefault("Cache-Control", "public, max-age=60, stale-while-revalidate=300")

    should_compress = (
        "gzip" in request.headers.get("Accept-Encoding", "").lower()
        and response.status_code < 300
        and not response.headers.get("Content-Encoding")
        and not request.path.startswith("/admin/")
        and response.mimetype in {"text/html", "text/css", "text/javascript", "application/javascript", "application/json"}
    )
    if should_compress:
        response.direct_passthrough = False
        body = response.get_data()
        if len(body) > 1024:
            response.set_data(gzip.compress(body, compresslevel=6))
            response.headers["Content-Encoding"] = "gzip"
            response.headers["Vary"] = "Accept-Encoding"
            response.headers["Content-Length"] = str(len(response.get_data()))
    return response

# ============================
# FLASK-LOGIN SETUP
# ============================
login_manager = LoginManager()
login_manager.login_view = "admin.login"
login_manager.init_app(app)

class AdminUser(UserMixin):
    id = "admin:1"  # single admin user
    is_admin = True

@login_manager.user_loader
def load_user(user_id):
    if user_id == "admin:1" or user_id == "1":
        return AdminUser()

    return None

# ============================
# REGISTER BLUEPRINT
# ============================
app.register_blueprint(admin_bp)

# ============================
# DB INIT
# ============================
db.init_app(app)

# with app.app_context():
#     db.create_all()
#     print("Database tables created")

# ============================
# PUBLIC ROUTES
# ============================
@app.route("/")
def home():
    try:
        latest_posts = (
            BlogPost.query
            .filter_by(is_published=True)
            .order_by(BlogPost.published_at.desc())
            .limit(3)
            .all()
        )
    except Exception:
        latest_posts = []
    return render_template("index.html", latest_posts=latest_posts)

@app.route("/services")
def services():
    return render_template("pages/services.html")

@app.route("/webdesign-agency-germany")
def webdesign_agency_germany():
    return render_template("pages/webdesign-agency-germany.html")

@app.route("/services/web-development")
def web_development():
    return render_template("pages/web-development.html")

@app.route("/services/app-development")
def app_development():
    return render_template("pages/app-development.html")

@app.route("/services/performance-marketing")
def performance_marketing():
    return render_template("pages/performance-marketing.html")

@app.route("/services/ai-automation")
def ai_automation():
    return render_template("pages/ai-automation.html")

@app.route("/software-development-company")
def software_development_company():
    return render_template("pages/software-development-company.html")

@app.route("/locations")
def locations():
    return render_template(
        "pages/locations.html",
        services=SERVICES,
        locations=LOCATIONS,
        extended_areas=EXTENDED_AREAS,
    )

@app.route("/<slug>")
def location_page(slug):
    page = LOCATION_PAGES.get(slug)
    if not page:
        abort(404)
    return render_template("pages/location_service.html", page=page, slug=slug, LOCATION_PAGES=LOCATION_PAGES)

@app.route("/work")
def work():
    return render_template("work.html")

@app.route("/our-work")
def our_work():
    return render_template("our-work.html")

# HRMS page hidden for now. To restore, uncomment this route, its sitemap
# entry below and the navbar link in templates/partials/navbar.html.
# @app.route("/hrms")
# def hrms():
#     return render_template("pages/hrms.html")

@app.route("/converter")
def converter():
    return render_template("pages/converter.html")


@ttl_cache(seconds=45, maxsize=128)
def fetch_blog_listing_data(page, search_query, active_category):
    posts_query = BlogPost.query.filter(BlogPost.is_published == True)

    if search_query:
        search_text = f"%{search_query}%"
        posts_query = posts_query.filter(
            db.or_(
                BlogPost.title.ilike(search_text),
                BlogPost.summary.ilike(search_text),
                BlogPost.content.ilike(search_text),
                BlogPost.author_name.ilike(search_text)
            )
        )

    if active_category:
        posts_query = posts_query.filter(BlogPost.category_id == uuid.UUID(active_category))

    featured = (
        BlogPost.query
        .filter_by(is_published=True)
        .order_by(BlogPost.published_at.desc())
        .first()
    )

    paginated_posts = (
        posts_query
        .order_by(BlogPost.published_at.desc())
        .paginate(page=page, per_page=8, error_out=False)
    )

    category_rows = (
        db.session.query(Category, db.func.count(BlogPost.id))
        .outerjoin(BlogPost, db.and_(BlogPost.category_id == Category.id, BlogPost.is_published == True))
        .group_by(Category.id)
        .order_by(Category.name.asc())
        .all()
    )

    recent = (
        BlogPost.query
        .filter_by(is_published=True)
        .order_by(BlogPost.published_at.desc())
        .limit(6)
        .all()
    )

    return featured, paginated_posts, category_rows, recent


@app.route("/blog")
def blog():
    page = request.args.get("page", 1, type=int)
    search_query = request.args.get("q", "", type=str).strip()
    active_category = request.args.get("category", "", type=str).strip()

    def ensure_blog_tables():
        try:
            db.create_all()
            return True
        except Exception:
            db.session.rollback()
            return False

    try:
        featured_post, posts, categories, recent_posts = fetch_blog_listing_data(page, search_query, active_category)
    except (ProgrammingError, OperationalError):
        db.session.rollback()
        if ensure_blog_tables():
            featured_post, posts, categories, recent_posts = fetch_blog_listing_data(page, search_query, active_category)
        else:
            class EmptyPagination:
                items = []
                page = 1
                pages = 0
                total = 0
                has_prev = False
                has_next = False
                prev_num = 1
                next_num = 1

                @staticmethod
                def iter_pages(*args, **kwargs):
                    return []

            featured_post = None
            posts = EmptyPagination()
            categories = []
            recent_posts = []
            flash("Blog storage is not ready yet. Please try again shortly.", "error")

    def estimate_read_time(content):
        plain_text = re.sub(r"<[^>]+>", " ", content or "")
        words = len(re.findall(r"\w+", plain_text))
        return max(1, math.ceil(words / 220))

    blog_cards = [
        {
            "id": post.id,
            "slug": post.slug,
            "title": post.title,
            "summary": post.summary,
            "featured_image": post.featured_image,
            "author_name": post.author_name,
            "category_name": post.category.name if post.category else "General",
            "published_label": post.published_at.strftime("%d %b %Y") if post.published_at else "Draft",
            "read_time": estimate_read_time(post.content)
        }
        for post in posts.items
    ]

    category_list = [
        {
            "id": str(category.id),
            "name": category.name,
            "count": count
        }
        for category, count in categories
    ]

    return render_template(
        "blog.html",
        featured_post=featured_post,
        posts=posts,
        blog_cards=blog_cards,
        categories=category_list,
        recent_posts=recent_posts,
        search_query=search_query,
        active_category=active_category
    )


@app.route("/newsletter/subscribe", methods=["POST"])
def newsletter_subscribe():
    email = request.form.get("email", "").strip()

    if not email or "@" not in email:
        flash("Please enter a valid email address.", "error")
        return redirect(url_for("blog"))

    flash("Thanks for subscribing. We'll share fresh insights soon.", "success")
    return redirect(url_for("thank_you"))

@app.route("/blog/<slug>")
def blog_detail(slug):
    def ensure_blog_tables():
        try:
            db.create_all()
            return True
        except Exception:
            db.session.rollback()
            return False

    try:
        post = BlogPost.query.filter_by(
            slug=slug,
            is_published=True
        ).first_or_404()
    except (ProgrammingError, OperationalError):
        db.session.rollback()
        if ensure_blog_tables():
            post = BlogPost.query.filter_by(
                slug=slug,
                is_published=True
            ).first_or_404()
        else:
            flash("Blog storage is not ready yet. Please try again shortly.", "error")
            return redirect(url_for("blog"))

    # increase view count
    post.view_count += 1
    db.session.commit()

    # =========================
    # RELATED POSTS (same category)
    # =========================
    related_posts = (
        BlogPost.query
        .filter(
            BlogPost.category_id == post.category_id,
            BlogPost.id != post.id,
            BlogPost.is_published == True
        )
        .order_by(BlogPost.published_at.desc())
        .limit(3)
        .all()
    )

    # =========================
    # POPULAR POSTS (by views)
    # =========================
    popular_posts = (
        BlogPost.query
        .filter(BlogPost.is_published == True)
        .order_by(BlogPost.view_count.desc())
        .limit(5)
        .all()
    )

    # =========================
    # CATEGORY COUNTS
    # =========================
    categories = (
        db.session.query(
            Category,
            db.func.count(BlogPost.id).label("post_count")
        )
        .join(BlogPost)
        .filter(BlogPost.is_published == True)
        .group_by(Category.id)
        .all()
    )

    return render_template(
        "blog_detail.html",
        post=post,
        related_posts=related_posts,
        popular_posts=popular_posts,
        categories=[
            {
                "name": c.name,
                "post_count": count
            }
            for c, count in categories
        ]
    )


@app.route("/contact", methods=["GET", "POST"])
def contact():
    if request.method == "POST":
        data = {
            "name": request.form.get("name", "").strip(),
            "email": request.form.get("email", "").strip(),
            "phone": request.form.get("phone", "").strip(),
            "subject": request.form.get("subject", "").strip()
            or request.form.get("service", "").strip()
            or "New Contact Form",
            "message": request.form.get("message", "").strip(),
        }

        if not all([data["name"], data["email"], data["message"]]) or "@" not in data["email"]:
            flash("Please fill all required fields.", "error")
            return redirect(url_for("contact"))

        try:
            ensure_contact_leads_table()
            lead = ContactLead(**data)
            db.session.add(lead)
            db.session.commit()
        except SQLAlchemyError as e:
            db.session.rollback()
            app.logger.error("Contact lead save error: %s", e)
            flash("Sorry, there was a problem saving your message. Please try again or email us directly.", "error")
            return redirect(url_for("contact"))

        try:
            recipient = os.getenv("CONTACT_EMAIL", app.config["MAIL_USERNAME"])
            msg = Message(
                subject=f"Contact Form: {data['subject']}",
                sender=app.config["MAIL_USERNAME"],
                recipients=[recipient],
                reply_to=data["email"],
                body=(
                    f"Name:    {data['name']}\n"
                    f"Email:   {data['email']}\n"
                    f"Phone:   {data['phone'] or 'Not provided'}\n"
                    f"Subject: {data['subject']}\n\n"
                    f"Message:\n{data['message']}\n\n"
                    f"Sent from: {request.host_url}contact\n"
                    f"Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                ),
            )
            mail.send(msg)
            lead.email_sent = True
            lead.email_error = None
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            app.logger.error("Contact form mail error: %s", e)
            lead = db.session.get(ContactLead, lead.id)
            if lead:
                lead.email_sent = False
                lead.email_error = str(e)[:1000]
                db.session.commit()

        flash("Your message has been received. We'll get back to you soon!", "success")

        return redirect(url_for("thank_you"))

    return render_template("contact.html")


@app.route("/thank-you")
def thank_you():
    get_flashed_messages()  # consume the contact-success flash; this page renders its own confirmation
    return render_template("thank-you.html")


@app.route("/about")
def about():
    return render_template("about.html")


@app.route("/privacy-policy")
def privacy_policy():
    return render_template("pages/privacy-policy.html")


@app.route("/terms-of-service")
def terms_of_service():
    return render_template("pages/terms-of-service.html")


@app.route("/refund-policy")
def refund_policy():
    return render_template("pages/refund-policy.html")


@app.route("/best-website-development-agency-india/")
def best_website_development_agency_india():
    return send_from_directory("ads-pages/best-website-development-agency-india", "index.html")

@app.route("/best-website-development-agency-india/<path:filename>")
def best_website_development_agency_india_static(filename):
    return send_from_directory("ads-pages/best-website-development-agency-india", filename)


# ============================
# SEO — SITEMAP & ROBOTS
# ============================
@app.route("/sitemap.xml")
def sitemap():
    base = SITE_URL
    today = datetime.utcnow().strftime("%Y-%m-%d")

    static_pages = [
        {"loc": base + "/",                                          "priority": "1.0", "changefreq": "weekly"},
        {"loc": base + "/services",                                  "priority": "0.9", "changefreq": "monthly"},
        {"loc": base + "/services/web-development",                  "priority": "0.85","changefreq": "monthly"},
        {"loc": base + "/services/app-development",                  "priority": "0.85","changefreq": "monthly"},
        {"loc": base + "/services/performance-marketing",            "priority": "0.85","changefreq": "monthly"},
        {"loc": base + "/services/ai-automation",                    "priority": "0.85","changefreq": "monthly"},
        {"loc": base + "/software-development-company",              "priority": "0.9", "changefreq": "monthly"},
        # {"loc": base + "/hrms",                                      "priority": "0.9", "changefreq": "monthly"},
        {"loc": base + "/webdesign-agency-germany",                  "priority": "0.8", "changefreq": "monthly"},
        {"loc": base + "/best-website-development-agency-india/",    "priority": "0.8", "changefreq": "monthly"},
        {"loc": base + "/locations",                                 "priority": "0.7", "changefreq": "monthly"},
        {"loc": base + "/work",                                      "priority": "0.7", "changefreq": "monthly"},
        {"loc": base + "/our-work",                                  "priority": "0.8", "changefreq": "monthly"},
        {"loc": base + "/blog",                                      "priority": "0.9", "changefreq": "daily"},
        {"loc": base + "/about",                                     "priority": "0.6", "changefreq": "yearly"},
        {"loc": base + "/contact",                                   "priority": "0.6", "changefreq": "yearly"},
        {"loc": base + "/converter",                                 "priority": "0.7", "changefreq": "monthly"},
        {"loc": base + "/privacy-policy",                            "priority": "0.3", "changefreq": "yearly"},
        {"loc": base + "/terms-of-service",                          "priority": "0.3", "changefreq": "yearly"},
        {"loc": base + "/refund-policy",                             "priority": "0.3", "changefreq": "yearly"},
    ]

    location_page_entries = [
        {
            "loc": base + "/" + slug,
            "priority": "0.85" if page["location"]["is_hq"] else "0.75",
            "changefreq": "monthly",
        }
        for slug, page in LOCATION_PAGES.items()
    ]
    static_pages += location_page_entries

    try:
        posts = BlogPost.query.filter_by(is_published=True).order_by(BlogPost.published_at.desc()).all()
    except Exception:
        posts = []

    blog_pages = [
        {
            "loc": base + "/blog/" + p.slug,
            "priority": "0.75",
            "changefreq": "monthly",
            "lastmod": p.updated_at.strftime("%Y-%m-%d") if p.updated_at else today,
        }
        for p in posts
    ]

    urls = ""
    for page in static_pages:
        urls += (
            f"  <url>\n"
            f"    <loc>{page['loc']}</loc>\n"
            f"    <lastmod>{today}</lastmod>\n"
            f"    <changefreq>{page['changefreq']}</changefreq>\n"
            f"    <priority>{page['priority']}</priority>\n"
            f"  </url>\n"
        )
    for page in blog_pages:
        urls += (
            f"  <url>\n"
            f"    <loc>{page['loc']}</loc>\n"
            f"    <lastmod>{page['lastmod']}</lastmod>\n"
            f"    <changefreq>{page['changefreq']}</changefreq>\n"
            f"    <priority>{page['priority']}</priority>\n"
            f"  </url>\n"
        )

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + urls +
        '</urlset>'
    )
    return Response(xml, mimetype="application/xml")


@app.route("/robots.txt")
def robots():
    base = SITE_URL
    content = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin/\n"
        "\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )
    return Response(content, mimetype="text/plain")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001, debug=env_flag("FLASK_DEBUG", False))

