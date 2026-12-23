-- migration-class: rewrite
-- The IRS raised the 2026 business rate from 72.5 to 76 cents per mile on
-- July 1, 2026 (Announcement 2026-11). Correct the reference row and every
-- account still on the original flat rate. Any other 2026 rate is kept.
-- This is the last built-in rate: accounts keep later years themselves.
UPDATE public.reference_mileage_rates
SET rate_h2_per_mi = 0.7600, h2_start_month = 7
WHERE year = 2026;

UPDATE public.mileage_rates
SET rate_h2_per_mi = 0.7600, h2_start_month = 7, updated_at = now()
WHERE year = 2026 AND rate_per_mi = 0.7250
    AND rate_h2_per_mi IS NULL AND h2_start_month IS NULL;
