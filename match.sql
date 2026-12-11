-- A case refers to one invoice, or to one payment with no invoice in this batch.
-- A missing reference never matches on amount alone.
WITH linked AS (
    SELECT i.batch,i.ref,i.customer,i.due,
           coalesce(sum(p.amount),0)::bigint AS paid,
           count(p.tx) AS n,
           bool_or(p.payer <> i.customer) AS wrong_payer,
           bool_and(p.amount = i.due) AS all_full,
           string_agg(DISTINCT p.payer, ', ' ORDER BY p.payer) AS payer,
           coalesce(array_agg(p.tx ORDER BY p.tx) FILTER (WHERE p.tx IS NOT NULL),
                    '{}'::text[]) AS operations
    FROM invoices i
    LEFT JOIN payments p ON p.batch=i.batch AND p.ref=i.ref
    WHERE i.batch=%(id)s
    GROUP BY i.batch,i.ref
)
INSERT INTO decisions (batch,case_id,ref,customer,payer,due,paid,operations,reason)
SELECT batch,ref,ref,customer,payer,due,paid,operations,
    CASE WHEN n=0 THEN 'missing'
         WHEN wrong_payer THEN 'payer'
         WHEN n>1 AND all_full THEN 'double'
         WHEN paid<due THEN 'under'
         WHEN paid>due THEN 'over'
         WHEN n>1 THEN 'split'
         ELSE 'exact' END
FROM linked
UNION ALL
SELECT p.batch, p.tx, p.ref, NULL, p.payer, NULL, p.amount, ARRAY[p.tx],
       CASE WHEN p.ref IS NULL THEN 'no_ref' ELSE 'unknown' END
FROM payments p
WHERE p.batch=%(id)s
  AND NOT EXISTS (SELECT 1 FROM invoices i WHERE i.batch=p.batch AND i.ref=p.ref);
