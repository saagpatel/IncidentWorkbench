"""CRUD for saved Jira CSV column mappings.

Federation port from IncidentReview (repository-renaissance
docs/INCIDENT-FEDERATION-DIFF.md, payload item 3). Mirrors
qir_core::profiles::jira: list (ordered by name, id), get, upsert (create when
id is absent, update when present), delete. The mapping is stored as JSON in
`jira_mapping_profiles.mapping_json`.

Errors are raised as typed exceptions the router maps to HTTP status:
MappingProfileInvalid (400) and MappingProfileNotFound (404).
"""

from sqlite3 import Connection

from models.federation import (
    JiraCsvMapping,
    JiraMappingProfile,
    JiraMappingProfileUpsert,
)


class MappingProfileError(Exception):
    """Base for mapping-profile failures."""


class MappingProfileInvalid(MappingProfileError):
    """The upsert payload is invalid (empty name or mapping without a title)."""


class MappingProfileNotFound(MappingProfileError):
    """No profile exists for the given id."""


def _row_to_profile(row) -> JiraMappingProfile:
    mapping = JiraCsvMapping.model_validate_json(row["mapping_json"])
    return JiraMappingProfile(id=row["id"], name=row["name"], mapping=mapping)


def list_profiles(conn: Connection) -> list[JiraMappingProfile]:
    rows = conn.execute(
        "SELECT id, name, mapping_json FROM jira_mapping_profiles ORDER BY name ASC, id ASC"
    ).fetchall()
    return [_row_to_profile(row) for row in rows]


def get_profile(conn: Connection, profile_id: int) -> JiraMappingProfile:
    row = conn.execute(
        "SELECT id, name, mapping_json FROM jira_mapping_profiles WHERE id = ?",
        (profile_id,),
    ).fetchone()
    if row is None:
        raise MappingProfileNotFound(f"Jira mapping profile {profile_id} not found")
    return _row_to_profile(row)


def upsert_profile(conn: Connection, upsert: JiraMappingProfileUpsert) -> JiraMappingProfile:
    if not upsert.name.strip():
        raise MappingProfileInvalid("Profile name is required")
    if not upsert.mapping.title.strip():
        raise MappingProfileInvalid("Mapping must include a title column")

    mapping_json = upsert.mapping.model_dump_json()

    if upsert.id is not None:
        cursor = conn.execute(
            "UPDATE jira_mapping_profiles SET name = ?, mapping_json = ? WHERE id = ?",
            (upsert.name, mapping_json, upsert.id),
        )
        if cursor.rowcount == 0:
            raise MappingProfileNotFound(f"Jira mapping profile {upsert.id} not found")
        conn.commit()
        return get_profile(conn, upsert.id)

    cursor = conn.execute(
        "INSERT INTO jira_mapping_profiles (name, mapping_json) VALUES (?, ?)",
        (upsert.name, mapping_json),
    )
    conn.commit()
    return get_profile(conn, cursor.lastrowid)


def delete_profile(conn: Connection, profile_id: int) -> None:
    cursor = conn.execute("DELETE FROM jira_mapping_profiles WHERE id = ?", (profile_id,))
    if cursor.rowcount == 0:
        raise MappingProfileNotFound(f"Jira mapping profile {profile_id} not found")
    conn.commit()
