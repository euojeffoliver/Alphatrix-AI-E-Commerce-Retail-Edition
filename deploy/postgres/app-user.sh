#!/bin/sh
# Usuario que a loja usa no banco: dono das tabelas dela e sem poder sobre o servidor PostgreSQL.
# Roda sozinho na criacao do banco e de novo depois de cada restauracao. Repetir nao faz mal.
#   docker exec alphatrix-postgres sh /docker-entrypoint-initdb.d/10-app-user.sh
set -e

psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" <<'SQL'
\getenv app POSTGRES_APP_USER
\getenv password POSTGRES_APP_PASSWORD
\getenv base POSTGRES_DB

SELECT format('CREATE ROLE %I', :'app')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'app') \gexec
ALTER ROLE :"app" WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD :'password';

-- So o administrador do banco pode instalar extensoes
CREATE EXTENSION IF NOT EXISTS btree_gist;
CREATE EXTENSION IF NOT EXISTS vector;

-- O dono do banco tambem manda no esquema public (PostgreSQL 15 em diante)
ALTER DATABASE :"base" OWNER TO :"app";

-- Depois de restaurar, as tabelas nascem do administrador. Sequencia ligada a uma tabela muda junto com ela
SELECT format('ALTER %s public.%I OWNER TO %I',
              CASE c.relkind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW' ELSE 'TABLE' END, c.relname, :'app')
FROM pg_class c
WHERE c.relnamespace = 'public'::regnamespace
  AND c.relkind IN ('r', 'p', 'v', 'S')
  AND NOT EXISTS (
    SELECT FROM pg_depend d
    WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype IN ('a', 'i', 'e')
  ) \gexec
SQL
