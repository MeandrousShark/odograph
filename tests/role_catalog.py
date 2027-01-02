"""Everything the database catalogs say about rights and structure.

`capture` reads one database as {part: sorted rows}. Two installs with the same
role contract and the same schema give equal captures. An access list that is
NULL is read as the default it stands for, so a right never differs only in how
it is stored. Columns carry no position: it follows the order of the
migrations.

Run `python tests/role_catalog.py capture OUT.json` with TEST_DATABASE_URL set,
or `python tests/role_catalog.py compare A.json B.json`.
"""
from __future__ import annotations

import json
import os
import sys

import psycopg

ROLES = "('odograph_migrate', 'odograph_bootstrap', 'odograph_control', 'odograph_runtime')"
OURS = "('public', 'odograph_service')"


def _extension_owned(catalog, oid):
    return (f"EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = '{catalog}'::regclass "
            f"AND d.objid = {oid} AND d.deptype = 'e')")


def _acl(acl, kind, owner):
    default = f"acldefault('{kind}', {owner})"
    return ("(SELECT array_agg(concat_ws(' ', pg_get_userbyid(x.grantor), "
            "CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(x.grantee) END, x.privilege_type, "
            f"x.is_grantable) ORDER BY 1) FROM aclexplode(COALESCE({acl}, {default})) x)")


_FUNCTION = "p.pronamespace::regnamespace::text IN " + OURS + " AND NOT " + _extension_owned("pg_proc", "p.oid")
_RELATION = "c.relnamespace::regnamespace::text IN " + OURS + " AND NOT " + _extension_owned("pg_class", "c.oid")

RIGHTS = {
    "roles": "SELECT rolname, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin, rolreplication, "
             "rolbypassrls, rolconnlimit, rolvaliduntil::text, rolpassword IS NOT NULL FROM pg_authid "
             "WHERE rolname IN " + ROLES,
    "memberships": "SELECT r.rolname, m.rolname, a.admin_option FROM pg_auth_members a "
                   "JOIN pg_roles r ON r.oid = a.roleid JOIN pg_roles m ON m.oid = a.member "
                   "WHERE r.rolname IN " + ROLES + " OR m.rolname IN " + ROLES,
    "role settings": "SELECT r.rolname, s.setdatabase <> 0, s.setconfig FROM pg_db_role_setting s "
                     "JOIN pg_roles r ON r.oid = s.setrole WHERE r.rolname IN " + ROLES,
    "database": f"SELECT pg_get_userbyid(datdba), {_acl('datacl', 'd', 'datdba')} FROM pg_database "
                "WHERE datname = current_database()",
    "schemas": f"SELECT nspname, pg_get_userbyid(nspowner), {_acl('nspacl', 'n', 'nspowner')} FROM pg_namespace "
               "WHERE nspname IN " + OURS,
    "default privileges": "SELECT pg_get_userbyid(defaclrole), defaclnamespace::regnamespace::text, defaclobjtype, "
                          "defaclacl::text FROM pg_default_acl",
    "relations": "SELECT c.oid::regclass::text, c.relkind, pg_get_userbyid(c.relowner), c.relrowsecurity, "
                 f"c.relforcerowsecurity, {_acl('c.relacl', 'r', 'c.relowner')} "
                 "FROM pg_class c WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND " + _RELATION,
    "sequences": "SELECT c.oid::regclass::text, pg_get_userbyid(c.relowner), "
                 f"{_acl('c.relacl', 's', 'c.relowner')} FROM pg_class c WHERE c.relkind = 'S' AND " + _RELATION,
    "column grants": "SELECT c.oid::regclass::text, a.attname, "
                     "(SELECT array_agg(concat_ws(' ', pg_get_userbyid(x.grantor), x.grantee::regrole, "
                     "x.privilege_type, x.is_grantable) ORDER BY 1) FROM aclexplode(a.attacl) x) "
                     "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
                     "WHERE a.attacl IS NOT NULL AND NOT a.attisdropped AND " + _RELATION,
    "policies": "SELECT schemaname, tablename, policyname, permissive, roles::text, cmd, qual, with_check "
                "FROM pg_policies",
    "functions": "SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig, "
                 f"{_acl('p.proacl', 'f', 'p.proowner')} FROM pg_proc p WHERE " + _FUNCTION,
}
STRUCTURE = {
    "function definitions": "SELECT p.oid::regprocedure::text, pg_get_functiondef(p.oid) FROM pg_proc p "
                            "WHERE p.prokind IN ('f', 'p') AND " + _FUNCTION,
    "columns": "SELECT c.oid::regclass::text, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, "
               "a.attidentity, a.attgenerated, a.attcollation::regcollation::text, "
               "pg_get_expr(ad.adbin, ad.adrelid) FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
               "LEFT JOIN pg_attrdef ad ON ad.adrelid = c.oid AND ad.adnum = a.attnum "
               "WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'p', 'v', 'm', 'f') AND "
               + _RELATION,
    "constraints": "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid), convalidated "
                   "FROM pg_constraint WHERE connamespace::regnamespace::text IN " + OURS
                   + " AND NOT " + _extension_owned("pg_class", "conrelid"),
    "indexes": "SELECT c.oid::regclass::text, pg_get_indexdef(i.indexrelid), pg_get_userbyid(x.relowner), "
               "i.indisvalid, i.indisready FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid "
               "JOIN pg_class x ON x.oid = i.indexrelid WHERE " + _RELATION,
    "triggers": "SELECT t.tgrelid::regclass::text, pg_get_triggerdef(t.oid), t.tgenabled FROM pg_trigger t "
                "WHERE NOT t.tgisinternal",
    "types": "SELECT t.oid::regtype::text, pg_get_userbyid(t.typowner), "
             "(SELECT array_agg(enumlabel ORDER BY enumsortorder) FROM pg_enum WHERE enumtypid = t.oid), "
             f"{_acl('t.typacl', 'T', 't.typowner')} "
             "FROM pg_type t WHERE t.typtype IN ('e', 'd') AND t.typnamespace::regnamespace::text IN " + OURS
             + " AND NOT " + _extension_owned("pg_type", "t.oid"),
}


def capture(database_url) -> dict[str, list]:
    with psycopg.connect(database_url) as conn:
        conn.execute("SET search_path = ''")
        return {part: json.loads(json.dumps(sorted(map(list, conn.execute(query).fetchall()), key=repr), default=str))
                for part, query in {**RIGHTS, **STRUCTURE}.items()}


def differences(before, after) -> dict[str, tuple[list, list]]:
    """{part: (rows only in before, rows only in after)} for every part that differs."""
    return {part: (gone, new) for part in {**before, **after}
            if (gone := [row for row in before.get(part, []) if row not in after.get(part, [])])
            + (new := [row for row in after.get(part, []) if row not in before.get(part, [])])}


def main(arguments):
    if arguments[0] == "capture":
        with open(arguments[1], "w") as out:
            json.dump(capture(os.environ["TEST_DATABASE_URL"]), out, indent=1)
        return 0
    found = differences(*(json.load(open(path)) for path in arguments[1:3]))
    for part, (gone, new) in found.items():
        for mark, rows in (("-", gone), ("+", new)):
            for row in rows:
                print(mark, part, json.dumps(row))
    return bool(found)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
