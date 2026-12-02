"""
camera trap archive service
"""

import base64
import csv
import hashlib
import logging
import math
import os
import secrets
import subprocess
import sys
import time
from argparse import Namespace
from datetime import datetime, timezone
from io import StringIO
from logging.handlers import WatchedFileHandler
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

import cv2
from dotenv import dotenv_values
from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from markupsafe import Markup
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import camtrap_banner_decoder
from geocoding import GeocodingError
from geocoding import reverse_geocode as lookup_address
from video_conversion import enqueue_conversion
from photo_media import PHOTO_EXTENSIONS
from sighting_fields import parse_pup_number
from sighting_codes import SightingCodeError, next_sighting_code

config_filename = Path(__file__).with_name(".env")

if not config_filename.is_file():
    print(".env not found")
    sys.exit()

config = dotenv_values(config_filename)

DATABASE_URL = config["db_url"]
APP_ROOT = config["app_root"]
UPLOAD_FOLDER = config["upload_folder"]
APP_SECRET_KEY = config["app_secret_key"]
DEBUG = bool(int(config["debug"]))
LOG_FILE = config["log_file"]


class MyFlask(Flask):
    def log_exception(self, exc_info):
        """send exceptions in Gunicorn logger."""
        logging.getLogger("gunicorn.error").error(
            "Exception during request", exc_info=exc_info
        )


app = MyFlask(__name__, static_url_path=f"{APP_ROOT.rstrip('/')}/static")
app.secret_key = APP_SECRET_KEY  # cambia in produzione
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["PHOTO_OCR_TIMEOUT_SECONDS"] = float(config.get("PHOTO_OCR_TIMEOUT_SECONDS") or "5")
if not math.isfinite(app.config["PHOTO_OCR_TIMEOUT_SECONDS"]) or app.config["PHOTO_OCR_TIMEOUT_SECONDS"] <= 0:
    raise ValueError("PHOTO_OCR_TIMEOUT_SECONDS must be a positive finite number")
app.config["TESSERACT_CMD"] = (
    config.get("TESSERACT_CMD") or "tesseract"
).strip() or "tesseract"
app.config["FFMPEG_CMD"] = (config.get("FFMPEG_CMD") or "ffmpeg").strip() or "ffmpeg"
camtrap_banner_decoder.pytesseract.pytesseract.tesseract_cmd = app.config[
    "TESSERACT_CMD"
]
app.config["SIGHTING_TIMEZONE"] = config.get("sighting_timezone", "Europe/Rome")
app.config["NOMINATIM_URL"] = config.get(
    "nominatim_url", "https://nominatim.openstreetmap.org/reverse"
)
app.config["NOMINATIM_USER_AGENT"] = config.get(
    "nominatim_user_agent", "camera_trap_archive/0.1"
)
app.config["GEOCODING_CACHE_PATH"] = Path(app.instance_path) / "geocoding.sqlite3"


# Logger applicatif
handler = WatchedFileHandler(LOG_FILE, encoding="utf-8")
handler.setFormatter(
    logging.Formatter(
        "%(asctime)s [%(process)d] [%(levelname)s] %(module)s:%(lineno)d - %(message)s"
    )
)
app.logger.addHandler(handler)
app.logger.setLevel(logging.INFO)
app.logger.propagate = False


if not os.path.exists(UPLOAD_FOLDER):
    os.makedirs(UPLOAD_FOLDER)

# PostgreSQL connection
engine = create_engine(DATABASE_URL)


def get_user(username):
    """Fetch an account and its access status from PostgreSQL."""
    with engine.connect() as conn:
        return (
            conn.execute(
                text(
                    "SELECT username, password_hash, fullname, institution, code, is_active, is_admin "
                    "FROM public.users WHERE username = :username"
                ),
                {"username": username},
            )
            .mappings()
            .fetchone()
        )


def login_required(f):
    from functools import wraps

    @wraps(f)
    def decorated_function(*args, **kwargs):
        user = get_user(session["username"]) if "username" in session else None
        if user is None or not user["is_active"]:
            session.clear()
            flash("Devi effettuare il login per accedere a questa pagina.", "danger")
            return redirect(url_for("login"))
        for field in ("username", "fullname", "institution", "code"):
            session[field] = user[field]
        session["is_admin"] = user["is_admin"]
        g.current_user = user
        return f(*args, **kwargs)

    return decorated_function


@app.route(APP_ROOT)
@app.route(f"{APP_ROOT}/")
@login_required
def index():
    return render_template("index.html")


@app.route(f"{APP_ROOT}/tools", methods=["GET"])
@login_required
def tools_page():
    """Show downloadable utilities for authenticated users."""
    return render_template("tools.html")


@app.route(f"{APP_ROOT}/administration", methods=["GET", "POST"])
@login_required
def administration():
    """Manage accounts, checking current administrator privileges on each request."""
    if not g.current_user["is_admin"]:
        abort(403)
    if "admin_csrf_token" not in session:
        session["admin_csrf_token"] = secrets.token_urlsafe(32)

    if request.method == "POST":
        if not secrets.compare_digest(
            session["admin_csrf_token"].encode(),
            request.form.get("csrf_token", "").encode(),
        ):
            abort(400)
        action = request.form.get("action")
        if action not in ("create", "save", "deactivate", "reactivate"):
            abort(400)
        username = request.form.get("username", "").strip()
        if not username:
            abort(400)
        values = {"username": username}
        if action in ("create", "save"):
            for field in ("fullname", "institution", "code"):
                values[field] = request.form.get(field, "").strip()
            password = request.form.get("password", "")
            if not all(values.values()) or (action == "create" and not password):
                flash("Compila tutti i campi obbligatori.", "danger")
                return redirect(url_for("administration"))
            values["is_admin"] = request.form.get("is_admin") == "1"
            values["is_active"] = request.form.get("is_active") == "1"
            if password:
                values["password_hash"] = generate_password_hash(password)
        try:
            with engine.begin() as conn:
                # Serialize account changes to protect the last active administrator.
                conn.execute(
                    text("LOCK TABLE public.users IN SHARE ROW EXCLUSIVE MODE")
                )
                actor = (
                    conn.execute(
                        text(
                            "SELECT is_active, is_admin FROM public.users WHERE username = :username"
                        ),
                        {"username": session["username"]},
                    )
                    .mappings()
                    .fetchone()
                )
                if actor is None or not actor["is_active"] or not actor["is_admin"]:
                    abort(403)
                if action == "create":
                    conn.execute(
                        text(
                            "INSERT INTO public.users "
                            "(username, password_hash, fullname, institution, code, is_active, is_admin) "
                            "VALUES (:username, :password_hash, :fullname, :institution, :code, :is_active, :is_admin)"
                        ),
                        values,
                    )
                else:
                    target = (
                        conn.execute(
                            text(
                                "SELECT is_active, is_admin FROM public.users WHERE username = :username"
                            ),
                            {"username": username},
                        )
                        .mappings()
                        .fetchone()
                    )
                    if target is None:
                        abort(404)
                    if action in ("deactivate", "reactivate"):
                        values["is_active"] = action == "reactivate"
                        values["is_admin"] = target["is_admin"]
                    if (
                        target["is_admin"]
                        and target["is_active"]
                        and not (values["is_admin"] and values["is_active"])
                    ):
                        count = conn.execute(
                            text(
                                "SELECT count(*) FROM public.users WHERE is_active AND is_admin"
                            )
                        ).scalar_one()
                        if count <= 1:
                            flash(
                                "Non puoi disattivare o rimuovere il ruolo dell'ultimo amministratore attivo.",
                                "danger",
                            )
                            return redirect(url_for("administration"))
                    if action == "save":
                        sql = (
                            "UPDATE public.users SET fullname = :fullname, institution = :institution, "
                            "code = :code, is_active = :is_active, is_admin = :is_admin"
                        )
                        if "password_hash" in values:
                            sql += ", password_hash = :password_hash"
                        sql += " WHERE username = :username"
                    else:
                        sql = "UPDATE public.users SET is_active = :is_active WHERE username = :username"
                    conn.execute(text(sql), values)
        except IntegrityError:
            flash(
                "Nome utente già esistente. Scegli un altro nome o riattiva il conto esistente.",
                "danger",
            )
        else:
            flash(
                "Utente creato." if action == "create" else "Utente aggiornato.",
                "success",
            )
        return redirect(url_for("administration"))

    with engine.connect() as conn:
        accounts = (
            conn.execute(
                text(
                    "SELECT username, fullname, institution, code, is_active, is_admin "
                    "FROM public.users ORDER BY username"
                )
            )
            .mappings()
            .all()
        )
    selected_username = request.args.get("username")
    selected = next(
        (user for user in accounts if user["username"] == selected_username), None
    )
    if selected_username is not None and selected is None:
        abort(404)
    return render_template("administration.html", accounts=accounts, selected=selected)


@app.route(APP_ROOT + "/nuovo_avvistamento", methods=["GET"])
@login_required
def nuovo_avvistamento():
    """
    Let the current user choose the source of a new sighting.
    """
    return render_template("nuovo_avvistamento.html")


@app.route(APP_ROOT + "/upload_camtrap_video_form")
@login_required
def upload_camtrap_video_form():
    """
    display form for uploading a video from camera trap
    """
    return render_template("upload_camtrap_video.html")


@app.route(APP_ROOT + "/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password", "")
        user = get_user(username)
        if (
            user is not None
            and user["is_active"]
            and check_password_hash(user["password_hash"], password)
        ):
            session.clear()
            for field in ("username", "fullname", "institution", "code"):
                session[field] = user[field]

            flash(
                f"Benvenuto, {session['fullname']} ({session['institution']})!",
                "success",
            )
            return redirect(url_for("index"))
        else:
            flash("Username o password non validi.", "danger")
    return render_template("login.html")


@app.route(APP_ROOT + "/logout")
def logout():
    session.clear()
    flash("Logout effettuato.", "success")
    return redirect(url_for("login"))


def list_user_scope(conn):
    """Resolve list ownership from the current database role, never from a client flag."""
    if not g.current_user["is_admin"]:
        return session["username"], {}
    users = (
        conn.execute(
            text(
                "SELECT username, fullname, is_active FROM public.users ORDER BY fullname, username"
            )
        )
        .mappings()
        .all()
    )
    labels = {
        user["username"]: f"{user['fullname'] or user['username']} ({user['username']})"
        for user in users
    }
    operator = request.args.get("operator") or None
    if operator is not None and operator not in labels:
        abort(404)
    return operator, dict(
        user_filter_options=users,
        owner_labels=labels,
        selected_operator=operator,
        selected_owner_label=labels.get(operator),
    )


@app.route(APP_ROOT + "/elenco_fototrappole", methods=["GET"])
@login_required
def elenco_fototrappole():
    """
    elenco fototrappola
    """
    with engine.connect() as conn:
        operator, user_context = list_user_scope(conn)
        sql = text(
            "SELECT * FROM fototrappole"
            + (" WHERE operator = :operator" if operator is not None else "")
        )
        fototrappole = (
            conn.execute(sql, {"operator": operator} if operator is not None else {})
            .mappings()
            .all()
        )
    return render_template(
        "elenco_fototrappole.html", fototrappole=fototrappole, **user_context
    )


@app.route(APP_ROOT + "/elenco_fototrappole/export.csv", methods=["GET"])
@login_required
def export_fototrappole_csv():
    """Export the camera traps visible under the same role and owner filter as the list."""
    with engine.connect() as conn:
        operator, user_context = list_user_scope(conn)
        fototrappole = (
            conn.execute(
                text(
                    "SELECT * FROM fototrappole"
                    + (" WHERE operator = :operator" if operator is not None else "")
                ),
                {"operator": operator} if operator is not None else {},
            )
            .mappings()
            .all()
        )

    def csv_text(value):
        """Keep text cells from being interpreted as spreadsheet formulas."""
        value = "" if value is None else str(value)
        if value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(
            ("=", "+", "-", "@")
        ):
            return "'" + value
        return value

    output = StringIO(newline="")
    writer = csv.writer(output, delimiter=";")
    headers = [
        "Codice",
        "Tipo",
        "Nome",
        "Data installazione",
        "Data fine",
        "Intersezione",
        "Latitudine",
        "Longitudine",
    ]
    if g.current_user["is_admin"]:
        headers.append("Utente")
    writer.writerow(headers)
    for foto in fototrappole:
        values = [
            csv_text(foto["codice"]),
            csv_text(foto["tipo"]),
            csv_text(f"{foto['nome'] or ''} {foto['cognome'] or ''}".strip()),
            foto["data_inizio"],
            foto["data_fine"],
            csv_text(foto.get("intersezioni", foto.get("intersezione"))),
            foto["latitudine"],
            foto["longitudine"],
        ]
        if g.current_user["is_admin"]:
            values.append(
                csv_text(
                    user_context["owner_labels"].get(foto["operator"], foto["operator"])
                )
            )
        writer.writerow(values)
    return Response(
        output.getvalue().encode("utf-8-sig"),
        mimetype="text/csv",
        headers={
            "Content-Disposition": 'attachment; filename="fototrappole.csv"',
            "Cache-Control": "private, no-store",
        },
    )


def video_preview_url(filename, create=False):
    """
    Return a cached 640-pixel-wide preview for any uploaded video.
    """
    filename = Path(filename).name
    source = Path(app.config["UPLOAD_FOLDER"]) / filename
    preview = source.with_name(source.name + ".preview-640.mp4")
    temporary = None
    try:
        try:
            source_mtime = source.stat().st_mtime
        except FileNotFoundError:
            source_mtime = None
        if (
            preview.is_file()
            and preview.stat().st_size > 0
            and (source_mtime is None or preview.stat().st_mtime >= source_mtime)
        ):
            return url_for("uploaded_file", filename=preview.name)
        if not create or not source.is_file():
            return None
        with NamedTemporaryFile(
            dir=source.parent, suffix=".mp4", delete=False
        ) as output:
            temporary = Path(output.name)
        subprocess.run(
            [
                app.config["FFMPEG_CMD"],
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(source),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-vf",
                "scale=w='trunc(min(640,iw)/2)*2':h=-2:out_range=tv",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-pix_fmt",
                "yuv420p",
                "-color_range",
                "tv",
                "-threads",
                "1",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                str(temporary),
            ],
            check=True,
            capture_output=True,
            timeout=15,
        )
        if temporary.stat().st_size == 0:
            raise OSError("FFmpeg produced an empty preview")
        temporary.replace(preview)
        return url_for("uploaded_file", filename=preview.name)
    except (OSError, subprocess.SubprocessError) as error:
        app.logger.warning("Video preview unavailable for %s: %s", filename, error)
        return None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def media_preview_url(filename, media_type="video", preview_file_name=None):
    """Return a cached photo or video preview without reprocessing the original."""
    if not filename:
        return None
    if media_type != "photo":
        return video_preview_url(filename)
    expected = filename + ".preview-1280.jpg"
    name = preview_file_name or expected
    if Path(filename).name != filename or name != expected:
        return None
    path = Path(app.config["UPLOAD_FOLDER"]) / name
    if not path.is_symlink() and path.is_file() and path.stat().st_size:
        return url_for("uploaded_file", filename=name)
    return None


def start_conversion_worker():
    """
    Start an independent worker; a database advisory lock prevents duplicates.
    """
    try:
        log_file = Path(app.instance_path) / "video-conversion.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("ab") as output:
            subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).parent / "scripts/run_video_conversions.py"),
                    "--watch",
                ],
                cwd=Path(__file__).parent,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError:
        app.logger.exception("Cannot start video conversion worker; jobs remain queued")


@app.route(APP_ROOT + "/video_conversion_status/<filename>", methods=["GET"])
@login_required
def video_conversion_status(filename):
    """Expose only the current user's conversion state and completed MP4."""
    with engine.connect() as conn:
        job = (
            conn.execute(
                text("""
            SELECT v.status, v.output_filename, t.status AS transfer_status,
                   d.status AS restore_status,
                   EXISTS (SELECT 1 FROM media m WHERE m.new_file_name = v.source_filename) AS saved
            FROM video_conversions v
            LEFT JOIN archive_transfers t ON t.source_filename = v.source_filename
            LEFT JOIN archive_downloads d ON d.source_filename = v.source_filename
            WHERE v.source_filename = :filename AND v.operator = :operator
        """),
                {"filename": filename, "operator": session["username"]},
            )
            .mappings()
            .fetchone()
        )
    if job is None:
        abort(404)
    if "archive_restore_csrf_token" not in session:
        session["archive_restore_csrf_token"] = secrets.token_urlsafe(32)
    download_available = (
        job["status"] == "completed"
        and bool(job["output_filename"])
        and (Path(app.config["UPLOAD_FOLDER"]) / job["output_filename"]).is_file()
    )
    return jsonify(
        status=job["status"],
        transfer_status=job.get("transfer_status"),
        saved=bool(job.get("saved")),
        restore_status=job.get("restore_status"),
        restore_url=url_for("restore_archive_video", filename=filename)
        if not download_available
        and job["status"] == "completed"
        and job.get("transfer_status") == "completed"
        and job.get("saved")
        else None,
        restore_csrf_token=session["archive_restore_csrf_token"],
        download_url=url_for("uploaded_file", filename=job["output_filename"])
        if download_available
        else None,
    )


@app.route(APP_ROOT + "/restore_archive_video/<filename>", methods=["POST"])
@login_required
def restore_archive_video(filename):
    """
    Queue recovery of the current user's saved and verified archive MP4.
    """
    token = session.get("archive_restore_csrf_token")
    if not token or not secrets.compare_digest(
        token.encode(), request.headers.get("X-CSRF-Token", "").encode()
    ):
        abort(400)
    from archive_download import enqueue_download

    with engine.begin() as conn:
        job = (
            conn.execute(
                text("""
            SELECT t.output_filename
            FROM video_conversions v
            JOIN archive_transfers t ON t.source_filename = v.source_filename
            WHERE v.source_filename = :filename AND v.operator = :operator
                AND v.status = 'completed' AND t.status = 'completed'
                AND t.output_filename = v.output_filename AND t.output_md5 = v.output_md5
                AND EXISTS (
                    SELECT 1 FROM media m JOIN sighting s ON s.id = m.sighting_id
                    WHERE m.new_file_name = v.source_filename AND s.operator = v.operator
                )
            FOR UPDATE OF v
        """),
                {"filename": filename, "operator": session["username"]},
            )
            .mappings()
            .fetchone()
        )
        if job is None:
            abort(404)
        output_filename = job["output_filename"]
        if Path(
            output_filename
        ).name != output_filename or not output_filename.endswith(".compressed.mp4"):
            abort(400)
        if (Path(app.config["UPLOAD_FOLDER"]) / output_filename).is_file():
            return jsonify(status="completed")
        enqueue_download(conn, filename)
    start_conversion_worker()
    return jsonify(status="pending"), 202


def extract_frame(video_path, time_sec):
    cap = cv2.VideoCapture(video_path)

    # Set video position (in milliseconds)
    cap.set(cv2.CAP_PROP_POS_MSEC, time_sec * 1000)

    success, frame = cap.read()
    if success:
        # target width
        new_width = 640
        # compute scale factor
        h, w = frame.shape[:2]
        scale = new_width / w
        new_height = int(h * scale)

        # resize frame
        resized = cv2.resize(frame, (new_width, new_height))

        ok, jpg = cv2.imencode(".jpg", resized)
        cap.release()
        if not ok:
            app.logger.error("Failed to extract frame from {video_path}")
            return None

        return jpg.tobytes()

    app.logger.error("Failed to extract frame from {video_path}")
    cap.release()
    return None


def get_editable_sighting(conn, sighting_id):
    """Load a sighting only for its owner or a current administrator."""
    parameters = {"sighting_id": sighting_id}
    owner_clause = ""
    if not g.current_user["is_admin"]:
        owner_clause = " AND operator = :operator"
        parameters["operator"] = session["username"]
    row = (
        conn.execute(
            text("SELECT * FROM sighting WHERE id = :sighting_id" + owner_clause),
            parameters,
        )
        .mappings()
        .fetchone()
    )
    if row is None:
        abort(404)
    return row


@app.route(
    "/get_fototrappola_data", methods=["GET"], endpoint="get_fototrappola_data_legacy"
)
@app.route(APP_ROOT + "/get_fototrappola_data", methods=["GET"])
@login_required
def get_fototrappola_data():
    camtrap_id = request.args.get("camtrap_id")
    if not camtrap_id:
        return ""
    with engine.connect() as conn:
        operator = session["username"]
        if "sighting_id" in request.args:
            sighting_id = request.args.get("sighting_id", type=int)
            if sighting_id is None:
                abort(400)
            operator = get_editable_sighting(conn, sighting_id)["operator"]
        fototrappola = (
            conn.execute(
                text(
                    "SELECT * FROM fototrappole WHERE codice = :codice AND operator = :operator"
                ),
                {"codice": camtrap_id, "operator": operator},
            )
            .mappings()
            .fetchone()
        )
    if fototrappola is None:
        abort(404)
    return render_template("fototrappola_details.html", fototrappola=fototrappola)


@app.route(APP_ROOT + "/next_sighting_code", methods=["GET"])
@login_required
def suggest_sighting_code():
    """Suggest a code from an owned camera and the sighting's local capture date."""
    value = request.args.get("date", "")
    try:
        capture_date = datetime.strptime(value, "%Y-%m-%d").date()
        if capture_date.isoformat() != value:
            raise ValueError
    except ValueError:
        return jsonify(error="Data non valida. Usa AAAA-MM-GG."), 400
    with engine.connect() as conn:
        camera = conn.execute(text("SELECT * FROM fototrappole WHERE codice=:camera AND operator=:operator"),
                              {"camera": request.args.get("camtrap_id", ""), "operator": session["username"]}).mappings().fetchone()
        if camera is None:
            abort(404)
        try:
            code = next_sighting_code(conn, capture_date, session.get("code"), camera)
        except SightingCodeError as error:
            return jsonify(error=str(error)), 409
    return jsonify(code=code)


@app.route(APP_ROOT + "/nuova_fototrappola", methods=["GET", "POST"])
@login_required
def nuova_fototrappola():
    """
    nuova fototrappola
    """
    if request.method == "GET":
        return render_template("nuova_fototrappola.html")


@app.route(APP_ROOT + "/fototrappola/<path:codice>", methods=["GET", "POST"])
@login_required
def edit_fototrappola(codice):
    """Edit an owned camera trap or let an administrator inspect another owner's data."""
    operator = (
        (request.args.get("operator") or session["username"])
        if g.current_user["is_admin"]
        else session["username"]
    )
    view_only = operator != session["username"]
    if request.method == "POST" and view_only:
        abort(403)
    identity = {"codice": codice, "operator": operator}
    with engine.connect() as conn:
        camera = (
            conn.execute(
                text(
                    "SELECT * FROM fototrappole WHERE codice = :codice AND operator = :operator"
                ),
                identity,
            )
            .mappings()
            .fetchone()
        )
    if camera is None:
        abort(404)

    if "fototrappola_csrf_token" not in session:
        session["fototrappola_csrf_token"] = secrets.token_urlsafe(32)
    values = dict(camera)
    if request.method == "POST":
        if not secrets.compare_digest(
            request.form.get("csrf_token", "").encode(),
            session["fototrappola_csrf_token"].encode(),
        ):
            abort(400)
        fields = (
            "tipo",
            "data_inizio",
            "data_fine",
            "nome",
            "cognome",
            "regione",
            "provincia",
            "comune",
            "location",
            "country",
            "latitudine",
            "longitudine",
            "altitudine",
            "intersezioni",
            "notes",
        )
        submitted = {field: request.form.get(field, "").strip() for field in fields}
        values.update(submitted)
        try:
            if not submitted["tipo"] or not submitted["data_inizio"]:
                raise ValueError("Tipo e data inizio sono obbligatori.")
            parameters = dict(submitted, **identity)
            for field in ("data_inizio", "data_fine"):
                parameters[field] = (
                    datetime.strptime(submitted[field], "%Y-%m-%d").date()
                    if submitted[field]
                    else None
                )
            for field, limit in (("latitudine", 90), ("longitudine", 180)):
                parameters[field] = float(submitted[field])
                if (
                    not math.isfinite(parameters[field])
                    or abs(parameters[field]) > limit
                ):
                    raise ValueError("Coordinate non valide.")
            parameters["altitudine"] = (
                float(submitted["altitudine"]) if submitted["altitudine"] else None
            )
            if parameters["altitudine"] is not None and not math.isfinite(
                parameters["altitudine"]
            ):
                raise ValueError("Altitudine non valida.")
            parameters["location"] = submitted["location"] or None
            parameters["notes"] = submitted["notes"] or None
        except (ValueError, OverflowError):
            flash(
                "Verifica i campi obbligatori, le date e le coordinate inserite.",
                "error",
            )
            return render_template(
                "nuova_fototrappola.html", is_edit=True, form_values=values
            ), 400

        try:
            with engine.begin() as conn:
                result = conn.execute(
                    text("""
                    UPDATE fototrappole SET
                        tipo = :tipo, data_inizio = :data_inizio, data_fine = :data_fine,
                        nome = :nome, cognome = :cognome, regione = :regione,
                        provincia = :provincia, comune = :comune, location = :location,
                        country = :country, latitudine = :latitudine,
                        longitudine = :longitudine, altitudine = :altitudine,
                        intersezioni = :intersezioni, notes = :notes
                    WHERE codice = :codice AND operator = :operator
                """),
                    parameters,
                )
        except Exception:
            app.logger.exception("Failed to update camera trap")
            flash("Errore durante il salvataggio della fototrappola.", "error")
            return render_template(
                "nuova_fototrappola.html", is_edit=True, form_values=values
            ), 500
        if result.rowcount == 0:
            abort(404)
        flash("Fototrappola aggiornata con successo!", "success")
        return redirect(
            url_for("elenco_fototrappole", operator=operator)
            if g.current_user["is_admin"]
            else url_for("elenco_fototrappole")
        )

    return render_template(
        "nuova_fototrappola.html", is_edit=True, form_values=values, view_only=view_only
    )


@app.route(APP_ROOT + "/reverse_geocode", methods=["GET"])
@login_required
def reverse_geocode():
    """Return administrative names for a camera trap's coordinates."""
    try:
        latitude = float(request.args.get("latitude", ""))
        longitude = float(request.args.get("longitude", ""))
        if not (
            math.isfinite(latitude)
            and math.isfinite(longitude)
            and -90 <= latitude <= 90
            and -180 <= longitude <= 180
        ):
            raise ValueError
    except (TypeError, ValueError):
        return jsonify(error="Coordinate non valide."), 400
    try:
        address = lookup_address(
            latitude,
            longitude,
            cache_path=app.config["GEOCODING_CACHE_PATH"],
            service_url=app.config["NOMINATIM_URL"],
            user_agent=app.config["NOMINATIM_USER_AGENT"],
        )
    except GeocodingError as error:
        response = jsonify(error=str(error))
        response.status_code = error.status
        if error.retry_after:
            response.headers["Retry-After"] = str(error.retry_after)
        return response
    return jsonify(address)


@app.route(APP_ROOT + "/save_info", methods=["POST"])
@login_required
def save_sighting():
    """
    save sighting into db
    """

    if "photo_upload_token" in request.form or request.form.get("media_type") == "photo":
        from photo_routes import save_photo_sighting
        return save_photo_sighting(sys.modules[__name__])
    if Path(request.form.get("new_file_name") or "").suffix.lower() in PHOTO_EXTENSIONS:
        abort(400)
    observer_name = request.form.get("operator", session.get("fullname", "")).strip()
    camtrap_id = request.form.get("camtrap_id")
    code = request.form.get("code")
    wolf_number = request.form.get("wolf_number")
    pup_number_input = request.form.get("pup_number", "")
    anomaly = request.form.get("anomaly", "")
    invalid_pup_number = False
    try:
        pup_number = parse_pup_number(pup_number_input)
    except ValueError as error:
        invalid_pup_number = True
        flash(str(error), "danger")
    scalp = request.form.get("scalp")
    notes = request.form.get("note") if request.form.get("note") else None
    latitude = request.form.get("latitude")
    longitude = request.form.get("longitude")
    coordinates_submitted = "latitude" in request.form or "longitude" in request.form
    transect_id = (
        request.form.get("transect_id") if request.form.get("transect_id") else None
    )

    original_file_name = request.form.get("original_file_name")
    new_file_name = request.form.get("new_file_name")
    file_content_md5 = request.form.get("file_content_md5")
    date = request.form.get("date", "").strip()
    time_ = request.form.get("time_", "").strip()
    timestamp = None
    invalid_timestamp = False
    if date or time_:
        try:
            for format_ in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    timestamp = datetime.strptime(f"{date} {time_}", format_)
                    break
                except ValueError:
                    continue
            else:
                raise ValueError("Invalid sighting date or time")
            timestamp = timestamp.replace(
                tzinfo=ZoneInfo(app.config["SIGHTING_TIMEZONE"])
            )
            # Reject local times skipped by the daylight-saving clock change.
            roundtrip = timestamp.astimezone(timezone.utc).astimezone(timestamp.tzinfo)
            if roundtrip.replace(tzinfo=None) != timestamp.replace(tzinfo=None):
                raise ValueError("Nonexistent local time")
        except ValueError:
            invalid_timestamp = True
    video_url = video_preview_url(new_file_name)

    with engine.connect() as conn:
        fototrappola = None
        if camtrap_id:
            fototrappola = (
                conn.execute(
                    text(
                        "SELECT * FROM fototrappole WHERE codice = :codice AND operator = :operator"
                    ),
                    {"codice": camtrap_id, "operator": session["username"]},
                )
                .mappings()
                .fetchone()
            )
        invalid_camera = bool(camtrap_id) and fototrappola is None
        if not coordinates_submitted and fototrappola is not None:
            latitude = fototrappola["latitudine"]
            longitude = fototrappola["longitudine"]
        invalid_coordinates = False
        coordinate_values = (latitude, longitude)
        if all(
            value is None or str(value).strip() == "" for value in coordinate_values
        ):
            latitude = longitude = None
        else:
            try:
                parsed_latitude, parsed_longitude = map(float, coordinate_values)
                if not (
                    math.isfinite(parsed_latitude)
                    and math.isfinite(parsed_longitude)
                    and -90 <= parsed_latitude <= 90
                    and -180 <= parsed_longitude <= 180
                ):
                    raise ValueError("Invalid sighting coordinates")
                latitude, longitude = parsed_latitude, parsed_longitude
            except (TypeError, ValueError, OverflowError):
                invalid_coordinates = True
        invalid_generated_code = False
        if (request.form.get("auto_sighting_code") == "1" and fototrappola is not None
                and timestamp is not None and not invalid_timestamp and not invalid_coordinates and not invalid_pup_number):
            try:
                code = next_sighting_code(conn, timestamp.date(), session.get("code"), fototrappola, lock=True)
            except SightingCodeError as error:
                invalid_generated_code = True
                flash(str(error), "danger")
        # Check the final code while the automatic series lock is held through insert.
        query = text("SELECT COUNT(*) FROM sighting WHERE code = :code")
        n_code = conn.execute(query, {"code": code}).scalar()
        if n_code or invalid_timestamp or invalid_coordinates or invalid_camera or invalid_pup_number or invalid_generated_code:
            if n_code:
                flash(
                    Markup(
                        f"Il codice dell'avistamento <b>{code}</b> è già presente nel database"
                    ),
                    "danger",
                )
            if invalid_timestamp:
                flash(
                    "Data o ora non valide. Usa AAAA-MM-GG e HH:MM:SS (o HH:MM), "
                    f"nel fuso orario {app.config['SIGHTING_TIMEZONE']}.",
                    "danger",
                )
            if invalid_coordinates:
                flash(
                    "Coordinate non valide. Compila entrambe le coordinate, con latitudine tra -90 e 90 e longitudine tra -180 e 180, oppure lascia entrambe vuote.",
                    "danger",
                )
            if invalid_camera:
                flash(
                    "La fototrappola selezionata non è disponibile per il tuo utente.",
                    "danger",
                )

            # list of fototrappole
            with engine.connect() as conn:
                fototrappole = (
                    conn.execute(
                        text(
                            "SELECT codice FROM fototrappole WHERE operator = :operator"
                        ),
                        {"operator": session["username"]},
                    )
                    .mappings()
                    .all()
                )

            return render_template(
                "upload_camtrap_sighting.html",
                original_file_name=original_file_name,
                new_file_name=str(new_file_name),
                video_url=video_url,
                operator=session["fullname"],
                observer_name=observer_name,
                code=code,
                date=date,
                time_=time_,
                file_content_md5=file_content_md5,
                camtrap_id=camtrap_id,
                wolf_number=wolf_number,
                pup_number=pup_number_input,
                anomaly=anomaly,
                notes=notes if notes is not None else "",
                latitude=latitude,
                longitude=longitude,
                transect_id=transect_id if transect_id is not None else "",
                scalp=scalp,
                fototrappole=fototrappole,
                fototrappola=fototrappola,
            )

        query = text("""
            INSERT INTO sighting
                (code, operator, observer_name, institution, timestamp, camtrap_id, scalp, transect_id, wolf_number, pup_number, anomaly, latitude, longitude, notes)
            VALUES
                (:code, :operator, :observer_name, :institution, :timestamp, :camtrap_id, :scalp, :transect_id, :wolf_number, :pup_number, :anomaly, :latitude, :longitude, :notes)
            RETURNING id;
        """)

        result = conn.execute(
            query,
            {
                "code": code,
                "operator": session["username"],
                "observer_name": observer_name or None,
                "institution": session["institution"],
                "timestamp": timestamp,
                "camtrap_id": camtrap_id,
                "scalp": scalp,
                "transect_id": transect_id if transect_id else None,
                "wolf_number": wolf_number,
                "pup_number": pup_number,
                "anomaly": anomaly if anomaly.strip() else None,
                "latitude": latitude,
                "longitude": longitude,
                "notes": notes,
            },
        )
        sighting_id = result.scalar()
        conn.commit()

        # save media
        jpg_content = extract_frame(
            str(Path(app.config["UPLOAD_FOLDER"]) / Path(new_file_name)), 1
        )

        # Use the same queue-row lock as completion to avoid missing the MP4 link.
        conversion = (
            conn.execute(
                text("""
            SELECT status, output_filename FROM video_conversions
            WHERE source_filename = :source AND operator = :operator FOR UPDATE
        """),
                {"source": new_file_name, "operator": session["username"]},
            )
            .mappings()
            .fetchone()
        )
        converted_file_name = (
            conversion["output_filename"]
            if conversion and conversion["status"] == "completed"
            else None
        )
        query = text("""
            INSERT INTO media
                (original_file_name, new_file_name, file_content_md5, sighting_id, image, converted_file_name)
            VALUES
                (:original_file_name, :new_file_name, :file_content_md5, :sighting_id, :image, :converted_file_name)
        """)

        result = conn.execute(
            query,
            {
                "original_file_name": original_file_name,
                "new_file_name": new_file_name,
                "file_content_md5": file_content_md5,
                "sighting_id": sighting_id,
                "image": jpg_content,
                "converted_file_name": converted_file_name,
            },
        )
        conn.commit()

        flash("Avistamento salvato.", "success")

    start_conversion_worker()
    return redirect(url_for("index"))


@app.route(APP_ROOT + "/save_fototrappola", methods=["POST"])
@login_required
def save_fototrappola():
    """
    save nuova fototrappola
    """
    if request.method == "POST":
        try:
            # Recupero dati dalla form
            codice = request.form.get("codice")
            tipo = request.form.get("tipo")
            data_inizio = request.form.get("data_inizio")
            data_fine = request.form.get("data_fine")
            nome = request.form.get("nome")
            cognome = request.form.get("cognome")
            regione = request.form.get("regione")
            provincia = request.form.get("provincia")
            comune = request.form.get("comune")
            location = request.form.get("location", "").strip() or None
            country = request.form.get("country", "Italia")
            latitudine = request.form.get("latitudine")
            longitudine = request.form.get("longitudine")
            altitudine = request.form.get("altitudine")
            intersezioni = request.form.get("intersezioni")
            notes = request.form.get("notes", "").strip() or None

            # Validazione minima (puoi ampliarla)
            if not codice or not tipo:
                flash("Codice e Tipo sono obbligatori", "error")
                return redirect(url_for("nuova_fototrappola"))

            # Query SQL parametrizzata (sicura contro SQL injection)
            query = text("""
                INSERT INTO fototrappole (
                    codice, tipo, data_inizio, data_fine, nome, cognome,
                    regione, provincia, comune, location, country,
                    latitudine, longitudine, altitudine, intersezioni, notes, operator
                )
                VALUES (
                    :codice, :tipo, :data_inizio, :data_fine, :nome, :cognome,
                    :regione, :provincia, :comune, :location, :country,
                    :latitudine, :longitudine, :altitudine, :intersezioni, :notes, :operator
                )
            """)

            # Esecuzione query
            with engine.connect() as conn:
                # Check the code within the current operator's camera traps.
                duplicate = conn.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM fototrappole "
                        "WHERE codice = :codice AND operator = :operator)"
                    ),
                    {"codice": codice, "operator": session["username"]},
                ).scalar()
                if duplicate:
                    flash(
                        "Esiste già una fototrappola con questo codice per il tuo utente.",
                        "error",
                    )
                    return redirect(url_for("nuova_fototrappola"))
                conn.execute(
                    query,
                    {
                        "codice": codice,
                        "tipo": tipo,
                        "data_inizio": data_inizio,
                        "data_fine": data_fine if data_fine != "" else None,
                        "nome": nome,
                        "cognome": cognome,
                        "regione": regione,
                        "provincia": provincia,
                        "comune": comune,
                        "location": location,
                        "country": country,
                        "latitudine": float(latitudine),
                        "longitudine": float(longitudine),
                        "altitudine": float(altitudine) if altitudine else None,
                        "intersezioni": intersezioni,
                        "notes": notes,
                        "operator": session["username"],
                    },
                )

                conn.commit()

            flash("Nuova fototrappola inserita con successo!", "success")
            return redirect(url_for("index"))

        except Exception as e:
            print("Errore INSERT fototrappola:", e)
            flash(f"Errore durante il salvataggio {e}", "error")
            return redirect(url_for("nuova_fototrappola"))


@app.route(APP_ROOT + "/sighting_list")
@login_required
def sighting_list():
    """List sightings under the current role, with optional owner and camera filters."""
    camtrap_id = request.args.get("camtrap_id")
    with engine.connect() as conn:
        operator, user_context = list_user_scope(conn)
        parameters = {"operator": operator} if operator is not None else {}
        owner_clause = " AND s.operator = :operator" if operator is not None else ""
        if camtrap_id is not None:
            parameters["camtrap_id"] = camtrap_id
            camera_exists = conn.execute(
                text(
                    "SELECT 1 FROM fototrappole WHERE codice = :camtrap_id"
                    + (" AND operator = :operator" if operator is not None else "")
                ),
                parameters,
            ).scalar()
            if camera_exists is None:
                abort(404)
        query = text(
            """
            SELECT s.id, s.code, s.operator, s.timestamp, s.camtrap_id, s.wolf_number, s.pup_number, s.anomaly,
                   s.scalp, s.observer_name,
                   CASE WHEN s.latitude IS NOT NULL AND s.longitude IS NOT NULL
                        THEN s.latitude ELSE f.latitudine END AS latitude,
                   CASE WHEN s.latitude IS NOT NULL AND s.longitude IS NOT NULL
                        THEN s.longitude ELSE f.longitudine END AS longitude,
                   CASE WHEN (s.latitude IS NULL OR s.longitude IS NULL)
                             AND (f.latitudine IS NOT NULL OR f.longitudine IS NOT NULL)
                        THEN 'fototrappola' ELSE '' END AS coordinate_source,
                   s.notes,
                   m.image, m.new_file_name, m.id AS media_id, m.media_type, m.preview_file_name
            FROM sighting s JOIN media m ON m.sighting_id = s.id
            LEFT JOIN fototrappole f ON f.codice = s.camtrap_id AND f.operator = s.operator
            WHERE 1 = 1
        """
            + owner_clause
            + (" AND s.camtrap_id = :camtrap_id" if camtrap_id is not None else "")
            + """
            ORDER BY s.timestamp DESC NULLS LAST, s.id DESC, m.id DESC
        """
        )
        rows = conn.execute(query, parameters).mappings().all()
    results = []
    for row in rows:
        sighting = dict(row)
        sighting["data_uri"] = (
            f"data:image/jpeg;base64,{base64.b64encode(row['image']).decode('ascii')}"
            if row["image"]
            else None
        )
        sighting["preview_url"] = (
            media_preview_url(row["new_file_name"], row["media_type"], row["preview_file_name"])
        )
        sighting["date_time"] = (
            row["timestamp"]
            .astimezone(ZoneInfo(app.config["SIGHTING_TIMEZONE"]))
            .strftime("%d/%m/%Y %H:%M:%S %Z")
            if row["timestamp"]
            else None
        )
        results.append(sighting)
    return render_template(
        "sighting_list.html", sightings=results, camtrap_id=camtrap_id, **user_context
    )


@app.route(APP_ROOT + "/upload_camtrap_video", methods=["POST"])
@login_required
def upload_camtrap_video():
    """
    save camera trap video
    extract time and date info
    rename video
    """

    video = request.files.get("video")

    if not video:
        app.logger.info("Nessun file video caricato")
        flash("Nessun file video caricato!", "danger")
        return redirect(url_for("index"))

    app.logger.info(f"new video {video.filename} uploaded by {session['fullname']}")

    # compute MD5 incrementally
    md5 = hashlib.md5()
    chunk_size = 8192  # 8 KB

    # Read the file stream in chunks
    for chunk in iter(lambda: video.stream.read(chunk_size), b""):
        md5.update(chunk)
    video.stream.seek(0)
    file_content_md5 = md5.hexdigest()
    app.logger.info(f"{file_content_md5=}")

    # check if md5 already in DB
    with engine.connect() as conn:
        query = text(
            "SELECT sighting.id AS id, code, operator, camtrap_id "
            "FROM media,sighting "
            "WHERE sighting.id = media.sighting_id AND file_content_md5 = :file_content_md5"
        )
        row = (
            conn.execute(query, {"file_content_md5": file_content_md5})
            .mappings()
            .fetchone()
        )
        if row is not None:
            flash(
                f'Il file {video.filename} è già presente nel database: {row["operator"]}, <a href="{APP_ROOT + "/view/"}{row["id"]}">{row["code"]}</a>, {row["camtrap_id"]}',
                "danger",
            )
            return redirect(url_for("upload_camtrap_video_form"))

    original_file_name = secure_filename(video.filename)

    app.logger.info(f"{original_file_name=}")

    # get new file name
    new_file_name = Path(
        f"{int(time.time())}_{secure_filename(session['username'])}_{secrets.token_hex(6)}"
    ).with_suffix(Path(original_file_name).suffix)
    app.logger.info(f"{new_file_name=}")

    save_path = Path(app.config["UPLOAD_FOLDER"]) / new_file_name
    video.save(save_path)

    # check date time
    data = camtrap_banner_decoder.extract_date_time(
        save_path,
        Namespace(
            debug=False,
        ),
    )
    app.logger.info(f"{data=}")

    with engine.begin() as conn:
        enqueue_conversion(
            conn, str(new_file_name), session["username"], file_content_md5
        )
    start_conversion_worker()
    video_url = video_preview_url(new_file_name, create=True)
    flash("Video caricato con successo!", "success")

    time_ = ""

    # default sighting code
    code: str = ""
    if data["date"]:
        code = f"A{data['date'][2:].replace('-', '')}{session['code']}"
    else:
        code = f"A{session['code']}"

    try:
        time_ = f"{data['time'][:2]}:{data['time'][2:4]}:{data['time'][4:6]}"
    except Exception:
        time_ = data["time"]

    # list of fototrappole
    with engine.connect() as conn:
        fototrappole = (
            conn.execute(
                text("SELECT codice FROM fototrappole WHERE operator = :operator"),
                {"operator": session["username"]},
            )
            .mappings()
            .all()
        )

    return render_template(
        "upload_camtrap_sighting.html",
        original_file_name=original_file_name,
        new_file_name=str(new_file_name),
        video_url=video_url,
        operator=session["fullname"],
        code=code,
        date=data["date"],
        time_=time_,
        file_content_md5=file_content_md5,
        fototrappole=fototrappole,
    )


@app.route(APP_ROOT + "/uploads/<filename>")
@login_required
def uploaded_file(filename):
    return send_from_directory(app.config["UPLOAD_FOLDER"], filename)


@app.route(APP_ROOT + "/edit_sighting/<int:sighting_id>", methods=["GET", "POST"])
@login_required
def edit_sighting(sighting_id):
    """Update sighting metadata without changing ownership, media or archive jobs."""
    if "sighting_csrf_token" not in session:
        session["sighting_csrf_token"] = secrets.token_urlsafe(32)
    if request.method == "POST" and not secrets.compare_digest(
        session["sighting_csrf_token"].encode(),
        request.form.get("csrf_token", "").encode(),
    ):
        abort(400)
    context_args = dict(
        operator=request.args.get("operator") if g.current_user["is_admin"] else None,
        camtrap_id=request.args.get("camtrap_id"),
    )
    view_url = url_for("view", sighting_id=sighting_id, **context_args)
    response_status = 200
    with engine.connect() as conn:
        row = get_editable_sighting(conn, sighting_id)
        owner = row["operator"]
        cameras = (
            conn.execute(
                text(
                    "SELECT * FROM fototrappole WHERE operator = :operator ORDER BY codice"
                ),
                {"operator": owner},
            )
            .mappings()
            .all()
        )
        camera_by_code = {camera["codice"]: camera for camera in cameras}
        camera = camera_by_code.get(row["camtrap_id"])
        timestamp = row["timestamp"]
        local_time = (
            timestamp.astimezone(ZoneInfo(app.config["SIGHTING_TIMEZONE"]))
            if timestamp
            else None
        )
        latitude, longitude = row["latitude"], row["longitude"]
        if (latitude is None or longitude is None) and camera is not None:
            latitude, longitude = camera["latitudine"], camera["longitudine"]
        values = dict(
            code=row["code"] or "",
            camtrap_id=row["camtrap_id"] or "",
            wolf_number=row["wolf_number"] if row["wolf_number"] is not None else "",
            pup_number=row["pup_number"] if row["pup_number"] is not None else "",
            anomaly=row["anomaly"] or "",
            observer_name=row["observer_name"],
            scalp=row["scalp"] or "",
            notes=row["notes"] or "",
            latitude=latitude,
            longitude=longitude,
            date=local_time.strftime("%Y-%m-%d") if local_time else "",
            time_=local_time.strftime("%H:%M:%S") if local_time else "",
        )
        if request.method == "POST":
            values.update(
                {
                    key: request.form.get(key, "").strip()
                    for key in (
                        "code",
                        "camtrap_id",
                        "wolf_number",
                        "pup_number",
                        "scalp",
                        "latitude",
                        "longitude",
                        "date",
                        "time_",
                    )
                }
            )
            values["notes"] = request.form.get("note", "")
            values["anomaly"] = request.form.get("anomaly", "")
            values["observer_name"] = (request.form.get("operator", values["observer_name"]) or "").strip()
            camera = camera_by_code.get(values["camtrap_id"])
            errors = []
            try:
                pup_number = parse_pup_number(values["pup_number"])
            except ValueError as error:
                errors.append(str(error))
            if not values["code"]:
                errors.append("Il codice dell'avvistamento è obbligatorio.")
            elif conn.execute(
                text(
                    "SELECT COUNT(*) FROM sighting WHERE code = :code AND id <> :sighting_id"
                ),
                {"code": values["code"], "sighting_id": sighting_id},
            ).scalar():
                errors.append(
                    "Il codice dell'avvistamento è già presente nel database."
                )
            if values["camtrap_id"] and camera is None:
                errors.append(
                    "La fototrappola selezionata non appartiene al proprietario dell'avvistamento."
                )
            try:
                wolf_number = int(values["wolf_number"])
                if not 0 <= wolf_number <= 120:
                    raise ValueError
            except ValueError:
                errors.append("Il numero di lupi deve essere un intero tra 0 e 120.")
            if not values["scalp"] or values["scalp"] not in {"C1", "C3", row["scalp"]}:
                errors.append("Seleziona un valore SCALP valido.")
            timestamp = None
            if values["date"] or values["time_"]:
                try:
                    for format_ in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                        try:
                            timestamp = datetime.strptime(
                                f"{values['date']} {values['time_']}", format_
                            )
                            break
                        except ValueError:
                            continue
                    else:
                        raise ValueError
                    timestamp = timestamp.replace(
                        tzinfo=ZoneInfo(app.config["SIGHTING_TIMEZONE"])
                    )
                    roundtrip = timestamp.astimezone(timezone.utc).astimezone(
                        timestamp.tzinfo
                    )
                    if roundtrip.replace(tzinfo=None) != timestamp.replace(tzinfo=None):
                        raise ValueError
                except ValueError:
                    errors.append(
                        "Data o ora non valide. Usa AAAA-MM-GG e HH:MM:SS (o HH:MM), nell'ora locale indicata."
                    )
            latitude = longitude = None
            if values["latitude"] or values["longitude"]:
                try:
                    latitude, longitude = (
                        float(values["latitude"]),
                        float(values["longitude"]),
                    )
                    if not (
                        math.isfinite(latitude)
                        and math.isfinite(longitude)
                        and -90 <= latitude <= 90
                        and -180 <= longitude <= 180
                    ):
                        raise ValueError
                except (ValueError, OverflowError):
                    errors.append(
                        "Coordinate non valide. Compila entrambe le coordinate oppure lascia entrambe vuote."
                    )
            if errors:
                for error in errors:
                    flash(error, "danger")
                response_status = 400
            else:
                try:
                    result = conn.execute(
                        text("""
                        UPDATE sighting SET code = :code, timestamp = :timestamp,
                            camtrap_id = :camtrap_id, wolf_number = :wolf_number,
                            pup_number = :pup_number, anomaly = :anomaly, observer_name = :observer_name,
                            scalp = :scalp, notes = :notes, latitude = :latitude, longitude = :longitude
                        WHERE id = :sighting_id AND operator = :operator
                    """),
                        dict(
                            sighting_id=sighting_id,
                            operator=owner,
                            observer_name=values["observer_name"] or None,
                            code=values["code"],
                            timestamp=timestamp,
                            camtrap_id=values["camtrap_id"] or None,
                            wolf_number=wolf_number,
                            pup_number=pup_number,
                            anomaly=values["anomaly"] if values["anomaly"].strip() else None,
                            scalp=values["scalp"],
                            notes=values["notes"] or None,
                            latitude=latitude,
                            longitude=longitude,
                        ),
                    )
                    conn.commit()
                except IntegrityError:
                    conn.rollback()
                    flash(
                        "Impossibile salvare: verifica il codice e i dati inseriti.",
                        "danger",
                    )
                    response_status = 400
                except Exception:
                    conn.rollback()
                    app.logger.exception("Failed to update sighting %s", sighting_id)
                    flash(
                        "Errore durante il salvataggio dell'avvistamento. Le modifiche non sono state salvate.",
                        "danger",
                    )
                    response_status = 500
                else:
                    if result.rowcount == 0:
                        abort(404)
                    flash("Avvistamento aggiornato con successo!", "success")
                    return redirect(view_url)
        media = (
            conn.execute(
                text(
                    "SELECT new_file_name, image, media_type, preview_file_name, capture_metadata FROM media WHERE sighting_id = :sighting_id ORDER BY id LIMIT 1"
                ),
                {"sighting_id": sighting_id},
            )
            .mappings()
            .fetchone()
        )
    filename = media["new_file_name"] if media else None
    is_photo = bool(media and media["media_type"] == "photo")
    from photo_routes import metadata_dict
    account = get_user(owner) or {}
    return render_template(
        "upload_camtrap_sighting.html",
        is_edit=True,
        is_photo=is_photo,
        photo_preview_url=media_preview_url(filename, "photo", media["preview_file_name"]) if is_photo else None,
        capture_metadata=metadata_dict(media["capture_metadata"]) if is_photo else {},
        sighting_id=sighting_id,
        edit_url=url_for("edit_sighting", sighting_id=sighting_id, **context_args),
        cancel_url=view_url,
        camera_details_url=url_for("get_fototrappola_data", sighting_id=sighting_id),
        operator=account.get("fullname") or owner,
        fototrappole=cameras,
        fototrappola=camera,
        new_file_name=filename,
        video_url=video_preview_url(filename) if filename and not is_photo else None,
        data_uri=f"data:image/jpeg;base64,{base64.b64encode(media['image']).decode('ascii')}"
        if media and media["image"]
        else None,
        original_scalp=row["scalp"],
        **values,
    ), response_status


@app.route(APP_ROOT + "/view/<int:sighting_id>")
@login_required
def view(sighting_id: int):
    """
    display sighting
    """
    parameters = {"sighting_id": sighting_id}
    owner_clause = ""
    if not g.current_user["is_admin"]:
        owner_clause = " AND s.operator = :operator"
        parameters["operator"] = session["username"]
    with engine.connect() as conn:
        query = text(
            """
            SELECT s.id, s.code, s.operator, s.camtrap_id, s.scalp, m.image,
                   s.wolf_number, s.pup_number, s.anomaly, s.observer_name, s.notes, m.new_file_name, m.id AS media_id,
                   m.media_type, m.preview_file_name,
                   CASE WHEN s.latitude IS NOT NULL AND s.longitude IS NOT NULL
                        THEN s.latitude ELSE f.latitudine END AS latitude,
                   CASE WHEN s.latitude IS NOT NULL AND s.longitude IS NOT NULL
                        THEN s.longitude ELSE f.longitudine END AS longitude,
                   CASE WHEN (s.latitude IS NULL OR s.longitude IS NULL)
                             AND (f.latitudine IS NOT NULL OR f.longitudine IS NOT NULL)
                        THEN 'fototrappola' ELSE '' END AS coordinate_source
            FROM sighting s LEFT JOIN media m ON m.sighting_id = s.id
            LEFT JOIN fototrappole f ON f.codice = s.camtrap_id AND f.operator = s.operator
            WHERE s.id = :sighting_id
        """
            + owner_clause
        )
        row = conn.execute(query, parameters).mappings().fetchone()

    if row is None:
        abort(404)
    user = get_user(row["operator"]) or {}
    return render_template(
        "view_sighting.html",
        row=row,
        preview_url=media_preview_url(row["new_file_name"], row["media_type"], row["preview_file_name"]),
        is_photo=row["media_type"] == "photo",
        archive_media_id=row["media_id"],
        user=user.get("fullname") or row["operator"],
        institution=user.get("institution", ""),
        list_url=url_for(
            "sighting_list",
            camtrap_id=request.args.get("camtrap_id"),
            operator=request.args.get("operator")
            if g.current_user["is_admin"]
            else None,
        ),
        new_file_name=row["new_file_name"]
        if row["operator"] == session["username"] or row["media_type"] == "photo"
        else None,
        data_uri=f"data:image/jpeg;base64,{base64.b64encode(row['image']).decode('ascii')}"
        if row["image"]
        else None,
    )


from photo_routes import register_photo_routes
register_photo_routes(app, sys.modules[__name__])


if __name__ == "__main__":
    app.run(debug=DEBUG, host="0.0.0.0", port=5000)
