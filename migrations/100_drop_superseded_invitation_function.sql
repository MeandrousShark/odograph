-- migration-class: rewrite
-- Migration 034 replaced this form of the function, which took no account
-- version, and left it behind. A restore brings it back with PostgreSQL's
-- default right for everyone to execute it. Nothing calls it.
DROP FUNCTION IF EXISTS public.issue_member_invitation(bigint, text, text);
