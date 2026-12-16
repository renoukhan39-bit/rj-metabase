CREATE VIEW default.north_revenue SQL SECURITY DEFINER AS
SELECT
    region,
    CAST(revenue AS Decimal(38, 2)) AS revenue,
    CAST(events AS Int64) AS events
FROM arrowflight('127.0.0.1:18842', 'revenue')
