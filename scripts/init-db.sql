-- Runs once when the local Postgres container is first created.
CREATE DATABASE sim_sources;
CREATE DATABASE jobs_app;

-- The read-only user our sync uses on the jobs app, like the one we'd ask the
-- acquired company to create on their read replica.
CREATE ROLE jobs_reader LOGIN PASSWORD 'reader';
\connect jobs_app
GRANT CONNECT ON DATABASE jobs_app TO jobs_reader;
GRANT USAGE ON SCHEMA public TO jobs_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE app IN SCHEMA public GRANT SELECT ON TABLES TO jobs_reader;
