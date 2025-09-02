from flask import Flask, request, jsonify
import mysql.connector
import os
import requests
from dotenv import load_dotenv
import sys
from datetime import datetime

load_dotenv()
app = Flask(__name__)

TMDB_API_KEY = os.getenv("TMDB_API_KEY")
OMDB_API_KEY = os.getenv("OMDB_API_KEY")

# Image bases (full URLs kept in DB)
TMDB_POSTER_BASE   = "https://image.tmdb.org/t/p/w500"
TMDB_BACKDROP_BASE = "https://image.tmdb.org/t/p/w780"
TMDB_PROFILE_BASE  = "https://image.tmdb.org/t/p/w185"


# ----------------------------
# DB helpers
# ----------------------------
def db_connect():
    cnx = mysql.connector.connect(
        host=os.getenv("MYSQL_HOST"),
        port=int(os.getenv("MYSQL_PORT")),
        user=os.getenv("MYSQL_USER"),
        password=os.getenv("MYSQL_PASSWORD"),
        database=os.getenv("MYSQL_DATABASE"),
        autocommit=False,
    )
    return cnx


def log_sql_result(cursor, description):
    if cursor.rowcount and cursor.rowcount > 0:
        print(f"[SUCCESS] {description}: {cursor.rowcount} row(s) affected")
    else:
        print(f"[NO CHANGE] {description}: No rows affected")
    sys.stdout.flush()


# ----------------------------
# API helpers
# ----------------------------
def fetch_tmdb_by_imdbid(imdb_id: str):
    """Movie details + credits + keywords via TMDB using imdb_id."""
    try:
        url = f"https://api.themoviedb.org/3/find/{imdb_id}"
        params = {"api_key": TMDB_API_KEY, "external_source": "imdb_id"}
        resp = requests.get(url, params=params, timeout=20).json()
        movie_results = resp.get("movie_results", [])
        if movie_results:
            tmdb_id = movie_results[0]["id"]
            details = requests.get(
                f"https://api.themoviedb.org/3/movie/{tmdb_id}",
                params={"api_key": TMDB_API_KEY, "append_to_response": "credits,keywords"},
                timeout=20,
            ).json()
            return details
    except Exception as e:
        print(f"[WARN] TMDB fetch error for {imdb_id}: {e}")
        sys.stdout.flush()
    return None


def fetch_tmdb_person(person_id: int):
    """TMDB person details (+ combined_credits for known-for)."""
    try:
        params = {"api_key": TMDB_API_KEY, "append_to_response": "combined_credits"}
        return requests.get(
            f"https://api.themoviedb.org/3/person/{person_id}",
            params=params,
            timeout=20,
        ).json()
    except Exception as e:
        print(f"[WARN] TMDB person fetch error {person_id}: {e}")
        sys.stdout.flush()
        return None


def fetch_omdb_by_imdbid(imdb_id: str):
    try:
        params = {"apikey": OMDB_API_KEY, "i": imdb_id}
        return requests.get("http://www.omdbapi.com/", params=params, timeout=20).json()
    except Exception as e:
        print(f"[WARN] OMDb fetch error for {imdb_id}: {e}")
        sys.stdout.flush()
        return None


# ----------------------------
# Normalizers / Parsers
# ----------------------------
def _known_for_from_combined(person_json, max_n=3):
    """Top titles from combined credits by vote_count then popularity."""
    try:
        cc = person_json.get("combined_credits", {}) if person_json else {}
        credits = (cc.get("cast") or []) + (cc.get("crew") or [])
        credits.sort(key=lambda x: (x.get("vote_count", 0), x.get("popularity", 0)), reverse=True)
        titles, seen = [], set()
        for c in credits:
            t = c.get("title") or c.get("name")
            if t and t not in seen:
                titles.append(t); seen.add(t)
                if len(titles) >= max_n:
                    break
        return ", ".join(titles) if titles else None
    except Exception:
        return None


def get_rotten_tomatoes_rating(omdb):
    if not omdb:
        return None
    for rating in omdb.get("Ratings", []):
        if rating.get("Source") == "Rotten Tomatoes":
            val = rating.get("Value")
            print("[DEBUG] Rotten Tomatoes:", val)
            sys.stdout.flush()
            return val
    return None


def get_vote_average(tmdb, omdb):
    try:
        if tmdb:
            va = tmdb.get("vote_average")
            if va is not None:
                return float(va)
    except Exception:
        pass
    try:
        if omdb:
            imdb_rating = omdb.get("imdbRating")
            if imdb_rating and imdb_rating != "N/A":
                return float(imdb_rating)
    except Exception:
        pass
    if omdb:
        for rating in omdb.get("Ratings", []):
            if rating.get("Source") == "Internet Movie Database":
                value = rating.get("Value")
                if value and "/" in value:
                    try:
                        return float(value.split("/")[0])
                    except Exception:
                        pass
    return None


def parse_release_date(tmdb, omdb):
    date_str = tmdb.get("release_date") if tmdb else None
    if date_str and isinstance(date_str, str) and len(date_str) == 10:
        try:
            y, m, d = date_str.split("-")
            y = int(y)
            if 1900 <= y <= 2100:
                return f"{y:04d}-{int(m):02d}-{int(d):02d}"
        except Exception:
            pass

    if omdb:
        omdb_date = omdb.get("Released")
        if omdb_date and omdb_date != "N/A":
            try:
                dt = datetime.strptime(omdb_date, "%d %b %Y")
                if 1900 <= dt.year <= 2100:
                    return dt.strftime("%Y-%m-%d")
            except Exception as e:
                print(f"[WARN] OMDb release date parse error: {e}")
                sys.stdout.flush()
    return None


def normalize_runtime(tmdb, omdb):
    if tmdb and tmdb.get("runtime") not in (None, "", "N/A"):
        try:
            return int(tmdb["runtime"])
        except Exception:
            pass
    if omdb:
        raw = omdb.get("Runtime")
        if raw and raw != "N/A":
            try:
                return int(str(raw).split()[0])
            except Exception:
                pass
    return None


def safe_text(value):
    if not value or str(value).strip().lower() in ("", "n/a", "none", "null"):
        return None
    return str(value).strip()


def split_people(raw):
    if not raw or raw == "N/A":
        return []
    parts = []
    for chunk in str(raw).replace(" / ", ",").split(","):
        name = chunk.strip()
        if name:
            parts.append(name)
    return parts


# ----------------------------
# Write helpers
# ----------------------------
def ensure_person(cursor, name, profession):
    """Fallback: minimal upsert by (name, profession)."""
    cursor.execute(
        "SELECT id FROM Person WHERE name=%s AND primaryProfession=%s LIMIT 1",
        (name, profession),
    )
    row = cursor.fetchone()
    if row:
        return row["id"]

    cursor.execute(
        "INSERT INTO Person (name, primaryProfession) VALUES (%s, %s)",
        (name, profession),
    )
    log_sql_result(cursor, f"Insert Person {name} [{profession}]")
    return cursor.lastrowid


def ensure_person_with_details(cursor, name, profession, job=None, tmdb_pid=None):
    """
    Upsert Person and fill birthYear, deathYear, knownForTitles, bio using TMDB.
    Does NOT require extra columns beyond: name, primaryProfession, job, birthYear, deathYear, knownForTitles, bio.
    """
    birthYear = deathYear = None
    bio = None
    knownFor = None

    if tmdb_pid:
        p = fetch_tmdb_person(tmdb_pid)
        if p:
            try:
                bday = safe_text(p.get("birthday"))
                if bday:
                    birthYear = int(bday[:4])
            except Exception:
                pass
            try:
                dday = safe_text(p.get("deathday"))
                if dday:
                    deathYear = int(dday[:4])
            except Exception:
                pass
            bio = safe_text(p.get("biography"))
            knownFor = _known_for_from_combined(p)

    if not job:
        job = "Actor" if profession == "Actor" else profession

    # Update existing (do not overwrite with NULLs)
    cursor.execute(
        "SELECT id FROM Person WHERE name=%s AND primaryProfession=%s LIMIT 1",
        (name, profession),
    )
    row = cursor.fetchone()
    if row:
        pid = row["id"]
        cursor.execute(
            """
            UPDATE Person SET
                job = COALESCE(%s, job),
                birthYear = COALESCE(%s, birthYear),
                deathYear = COALESCE(%s, deathYear),
                knownForTitles = COALESCE(%s, knownForTitles),
                bio = COALESCE(%s, bio)
            WHERE id=%s
            """,
            (job, birthYear, deathYear, knownFor, bio, pid),
        )
        log_sql_result(cursor, f"Update Person {name}")
        return pid

    # Insert new
    cursor.execute(
        """
        INSERT INTO Person (name, primaryProfession, job, birthYear, deathYear, knownForTitles, bio)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
        """,
        (name, profession, job, birthYear, deathYear, knownFor, bio),
    )
    log_sql_result(cursor, f"Insert Person {name} [{profession}]")
    return cursor.lastrowid


def link_movie_person(cursor, imdb_id, person_id):
    cursor.execute(
        "INSERT IGNORE INTO MoviePerson (imdb_id, person_id) VALUES (%s, %s)",
        (imdb_id, person_id),
    )
    log_sql_result(cursor, f"Link MoviePerson imdb={imdb_id}, person_id={person_id}")


def _awards_table_has_name(cursor):
    """Detect if Awards table has a 'name' column."""
    try:
        cursor.execute("SHOW COLUMNS FROM Awards LIKE 'name'")
        return cursor.fetchone() is not None
    except mysql.connector.Error:
        return False


def upsert_awards(cursor, imdb_id, overview_text):
    """
    Store an Awards row (overview) and link via MovieAwards.
    Works whether Awards has a 'name' column or not.
    """
    if not overview_text:
        return

    cursor.execute("SELECT id FROM Awards WHERE overview=%s LIMIT 1", (overview_text,))
    row = cursor.fetchone()
    if row:
        award_id = row["id"]
    else:
        if _awards_table_has_name(cursor):
            try:
                cursor.execute(
                    "INSERT INTO Awards (name, overview) VALUES (%s, %s)",
                    ("OMDb Awards Summary", overview_text),
                )
            except mysql.connector.Error:
                cursor.execute("INSERT INTO Awards (overview) VALUES (%s)", (overview_text,))
        else:
            cursor.execute("INSERT INTO Awards (overview) VALUES (%s)", (overview_text,))
        log_sql_result(cursor, "Insert Awards")
        award_id = cursor.lastrowid

    cursor.execute(
        "INSERT IGNORE INTO MovieAwards (imdb_id, award_id) VALUES (%s, %s)",
        (imdb_id, award_id),
    )
    log_sql_result(cursor, f"Insert MovieAwards imdb={imdb_id}, award_id={award_id}")


# ----------------------------
# Main enrichment
# ----------------------------
def enrich_movie_and_related(imdb_id):
    # -------- WRITE TXN --------
    dbw = db_connect()
    wc = dbw.cursor(dictionary=True)

    # Ensure movie exists
    wc.execute("SELECT * FROM Movie WHERE imdb_id=%s LIMIT 1", (imdb_id,))
    movie_row = wc.fetchone()
    if not movie_row:
        dbw.rollback()
        dbw.close()
        return None

    tmdb = fetch_tmdb_by_imdbid(imdb_id)
    omdb = fetch_omdb_by_imdbid(imdb_id)

    if not tmdb and not omdb:
        dbw.rollback()
        dbw.close()
        return None

    try:
        # Movie fields
        poster_url = (
            f"{TMDB_POSTER_BASE}{tmdb['poster_path']}" if tmdb and tmdb.get("poster_path")
            else (safe_text(omdb.get("Poster")) if omdb else None)
        )
        if poster_url and poster_url.upper() == "N/A":
            poster_url = None

        backdrop_url = (
            f"{TMDB_BACKDROP_BASE}{tmdb['backdrop_path']}" if tmdb and tmdb.get("backdrop_path")
            else None
        )

        overview = safe_text(tmdb.get("overview") if tmdb else None) or safe_text(
            omdb.get("Plot") if omdb else None
        )
        release_date = parse_release_date(tmdb, omdb)
        original_language = tmdb.get("original_language") if tmdb else None
        popularity = tmdb.get("popularity") if tmdb else None
        vote_average = get_vote_average(tmdb, omdb)
        runtime = normalize_runtime(tmdb, omdb)
        budget = tmdb.get("budget") if tmdb else None
        revenue = tmdb.get("revenue") if tmdb else None
        status = safe_text(tmdb.get("status") if tmdb else None)
        tagline = safe_text(tmdb.get("tagline") if tmdb else None)
        homepage = safe_text(tmdb.get("homepage") if tmdb else None)
        tomatoes = get_rotten_tomatoes_rating(omdb)


        wc.execute(
            """
            UPDATE Movie SET
                poster_path=%s,
                overview=%s,
                release_date=%s,
                status=%s,
                original_language=%s,
                popularity=%s,
                budget=%s,
                revenue=%s,
                runtime=%s,
                vote_average=%s,
                tagline=%s,
                homepage=%s,
                backdrop_path=%s,
                tomatoes=%s
            WHERE imdb_id=%s
            """,
            (
                poster_url,
                overview,
                release_date,
                status,
                original_language,
                popularity,
                budget,
                revenue,
                runtime,
                vote_average,
                tagline,
                homepage,
                backdrop_url,
                tomatoes,
                imdb_id,
            ),
        )
        log_sql_result(wc, "Update Movie")

        # Genres
        if tmdb and tmdb.get("genres"):
            for g in tmdb["genres"]:
                wc.execute(
                    "INSERT IGNORE INTO Genre (genre_id, genre_name) VALUES (%s, %s)",
                    (g["id"], g["name"]),
                )
                wc.execute(
                    """
                    INSERT IGNORE INTO MovieGenre (movie_id, genre_id, imdb_id)
                    VALUES ((SELECT movie_id FROM Movie WHERE imdb_id=%s), %s, %s)
                    """,
                    (imdb_id, g["id"], imdb_id),
                )
        elif omdb and safe_text(omdb.get("Genre")):
            for name in [s.strip() for s in omdb["Genre"].split(",")]:
                wc.execute("INSERT IGNORE INTO Genre (genre_name) VALUES (%s)", (name,))
                wc.execute(
                    """
                    INSERT IGNORE INTO MovieGenre (movie_id, genre_id, imdb_id)
                    VALUES (
                        (SELECT movie_id FROM Movie WHERE imdb_id=%s),
                        (SELECT genre_id FROM Genre WHERE genre_name=%s),
                        %s
                    )
                    """,
                    (imdb_id, name, imdb_id),
                )

        # Keywords (TMDB)
        if tmdb and tmdb.get("keywords", {}).get("keywords"):
            for kw in tmdb["keywords"]["keywords"]:
                wc.execute(
                    "INSERT IGNORE INTO Keyword (keyword_id, keyword_name) VALUES (%s, %s)",
                    (kw["id"], kw["name"]),
                )
                wc.execute(
                    """
                    INSERT IGNORE INTO MovieKeyword (movie_id, keyword_id, imdb_id)
                    VALUES ((SELECT movie_id FROM Movie WHERE imdb_id=%s), %s, %s)
                    """,
                    (imdb_id, kw["id"], imdb_id),
                )

        # Companies
        if tmdb and tmdb.get("production_companies"):
            for comp in tmdb["production_companies"]:
                wc.execute(
                    "INSERT IGNORE INTO ProductionCompany (company_id, company_name) VALUES (%s, %s)",
                    (comp["id"], comp["name"]),
                )
                wc.execute(
                    """
                    INSERT IGNORE INTO MovieProductionCompany (company_id, imdb_id, movie_id)
                    VALUES (%s, %s, (SELECT movie_id FROM Movie WHERE imdb_id=%s))
                    """,
                    (comp["id"], imdb_id, imdb_id),
                )
        elif omdb and safe_text(omdb.get("Production")):
            for cname in [s.strip() for s in omdb["Production"].split(",")]:
                if cname and cname.upper() != "N/A":
                    wc.execute(
                        "INSERT IGNORE INTO ProductionCompany (company_name) VALUES (%s)",
                        (cname,),
                    )
                    wc.execute(
                        """
                        INSERT IGNORE INTO MovieProductionCompany (company_id, imdb_id, movie_id)
                        VALUES (
                            (SELECT company_id FROM ProductionCompany WHERE company_name=%s),
                            %s,
                            (SELECT movie_id FROM Movie WHERE imdb_id=%s)
                        )
                        """,
                        (cname, imdb_id, imdb_id),
                    )

        # Awards
        awards_str = safe_text(omdb.get("Awards") if omdb else None)
        if awards_str:
            upsert_awards(wc, imdb_id, awards_str)

        # ---- People via TMDB credits (rich) + OMDb fallback ----
        linked = set()

        if tmdb and tmdb.get("credits"):
            crew = tmdb["credits"].get("crew") or []
            cast = tmdb["credits"].get("cast") or []

            # Directors
            for c in crew:
                if c.get("job") == "Director":
                    pid = ensure_person_with_details(
                        wc, c.get("name"), "Director", job="Director", tmdb_pid=c.get("id")
                    )
                    link_movie_person(wc, imdb_id, pid)
                    linked.add(("Director", c.get("name")))

            # Writers
            for c in crew:
                if c.get("department") == "Writing" or c.get("job") in ("Writer", "Screenplay"):
                    pid = ensure_person_with_details(
                        wc, c.get("name"), "Writer", job=c.get("job") or "Writer", tmdb_pid=c.get("id")
                    )
                    link_movie_person(wc, imdb_id, pid)
                    linked.add(("Writer", c.get("name")))

            # Actors (limit to top N)
            for c in cast[:15]:
                pid = ensure_person_with_details(
                    wc, c.get("name"), "Actor", job="Actor", tmdb_pid=c.get("id")
                )
                link_movie_person(wc, imdb_id, pid)
                linked.add(("Actor", c.get("name")))

        # OMDb fallback for any missing names
        for name in split_people(omdb.get("Director") if omdb else None):
            key = ("Director", name)
            if key not in linked:
                pid = ensure_person(wc, name, "Director")
                link_movie_person(wc, imdb_id, pid)

        for name in split_people(omdb.get("Writer") if omdb else None):
            key = ("Writer", name)
            if key not in linked:
                pid = ensure_person(wc, name, "Writer")
                link_movie_person(wc, imdb_id, pid)

        for name in split_people(omdb.get("Actors") if omdb else None):
            key = ("Actor", name)
            if key not in linked:
                pid = ensure_person(wc, name, "Actor")
                link_movie_person(wc, imdb_id, pid)

        # Commit write transaction
        dbw.commit()
    except mysql.connector.Error as err:
        print("[ERROR] SQL error:", err)
        sys.stdout.flush()
        dbw.rollback()
        dbw.close()
        return None
    except Exception as e:
        print("[ERROR] Enrichment error:", e)
        sys.stdout.flush()
        dbw.rollback()
        dbw.close()
        return None
    finally:
        dbw.close()

    # -------- READ BACK (fresh connection) --------
    dbr = db_connect()
    rc = dbr.cursor(dictionary=True)

    rc.execute("SELECT * FROM Movie WHERE imdb_id=%s", (imdb_id,))
    movie = rc.fetchone()

    rc.execute(
        """
        SELECT g.* FROM Genre g
        JOIN MovieGenre mg ON g.genre_id = mg.genre_id
        WHERE mg.imdb_id=%s
        """,
        (imdb_id,),
    )
    genres = rc.fetchall()

    rc.execute(
        """
        SELECT k.* FROM Keyword k
        JOIN MovieKeyword mk ON k.keyword_id = mk.keyword_id
        WHERE mk.imdb_id=%s
        """,
        (imdb_id,),
    )
    keywords = rc.fetchall()

    rc.execute(
        """
        SELECT pc.* FROM ProductionCompany pc
        JOIN MovieProductionCompany mpc ON pc.company_id = mpc.company_id
        WHERE mpc.imdb_id=%s
        """,
        (imdb_id,),
    )
    companies = rc.fetchall()

    rc.execute(
        """
        SELECT p.* FROM Person p
        JOIN MoviePerson mp ON p.id = mp.person_id
        WHERE mp.imdb_id=%s
        """,
        (imdb_id,),
    )
    people = rc.fetchall()

    rc.execute(
        """
        SELECT a.* FROM Awards a
        JOIN MovieAwards ma ON a.id = ma.award_id
        WHERE ma.imdb_id=%s
        """,
        (imdb_id,),
    )
    awards = rc.fetchall()

    dbr.close()

    return {
        "movie": movie,
        "genres": genres,
        "keywords": keywords,
        "companies": companies,
        "people": people,
        "awards": awards,
    }


# ----------------------------
# API route
# ----------------------------
@app.route("/enrich_movie", methods=["GET"])
def api_enrich_movie():
    imdb_id = request.args.get("imdb_id")
    if not imdb_id:
        return jsonify({"error": "Missing imdb_id"}), 400
    result = enrich_movie_and_related(imdb_id)
    if not result:
        return jsonify({"error": "Not found"}), 404
    return jsonify(result)


if __name__ == "__main__":
    app.run(port=8000, debug=True)
