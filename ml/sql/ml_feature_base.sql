-- ml_feature_base: one row per inspection (real ones from fct_inspections, plus one synthetic "scoring" row
-- per active license dated score_date), with every model feature. ml/src/features.py splits it into
--   ml_features          real routine inspections (training; has the target)
--   ml_scoring_features  the synthetic rows (scoring; no target)
-- Spec: ml/dbt_feature_spec.md §4-§5. Placeholders {project} {marts} {intermediate} {score_date} are filled in
-- by features.py.
--
-- Why one query for both: the scoring row is just "a routine inspection on score_date", so it goes through the
-- exact same window code as a training row and the two tables cannot drift apart (spec §5).
-- It cannot leak into real rows: score_date is later than every real inspection (features.py checks this),
-- so the synthetic row is the last row of its license and every window below ends at 1 PRECEDING.
-- Its NULL outcome columns (n_*, target, result_fail) are therefore never summed or lagged into a real row.
--
-- History features copy int_inspection_history (dbt/models/intermediate/int_inspection_history.sql) line for
-- line; features.py's parity check compares them. Area signals adapt ml/sql/int_inspection_area_signals.sql.
--
-- Rules (spec §1): a feature for date D uses only data from before D; NULL means unknown, not zero;
-- no current-snapshot license fields and no outcome of the same visit are features.

with real_inspections as (
    select
        inspection_id,
        license_number,
        inspection_date,
        result_code,
        result_fail,
        n_violations,
        n_critical,
        n_major,
        target,
        is_routine,
        license_category,
        false                                                           as is_scoring_row
    from `{project}.{marts}.fct_inspections`
),

-- One pretend routine inspection per active license on score_date. is_active_license picks the population
-- only; it is never a feature.
scoring_rows as (
    select
        farm_fingerprint(concat(license_number, '|score|', '{score_date}')) as inspection_id,
        license_number,
        date '{score_date}'                                             as inspection_date,
        cast(null as string)                                            as result_code,
        cast(null as bool)                                              as result_fail,
        cast(null as int64)                                             as n_violations,
        cast(null as int64)                                             as n_critical,
        cast(null as int64)                                             as n_major,
        cast(null as int64)                                             as target,
        true                                                            as is_routine,
        license_category,
        true                                                            as is_scoring_row
    from `{project}.{marts}.dim_establishment`
    where is_active_license
),

inspections as (
    select * from real_inspections
    union all
    select * from scoring_rows
),

-- ---------------------------------------------------------------------------------------------------------
-- 1. History features (same definitions as int_inspection_history)
-- ---------------------------------------------------------------------------------------------------------

-- Recomputed over the union (not taken from fct_inspections) so the scoring row gets them too.
sequenced as (
    select
        *,
        lag(inspection_date) over w                                     as prev_inspection_date,
        lag(result_fail) over w                                         as prev_result_fail,
        cast(inspection_date >= '2020-01-01' as int64)                  as fda_code_era
    from inspections
    window w as (partition by license_number order by inspection_date)
),

-- For each routine visit, the target of the routine visit before it (for prev2_routine_target).
routine_sequence as (
    select
        inspection_id,
        lag(target) over (partition by license_number order by inspection_date) as prev_routine_target
    from sequenced
    where is_routine
),

base as (
    select
        s.*,
        date_diff(s.inspection_date, s.prev_inspection_date, day)       as days_since_prev,
        r.prev_routine_target
    from sequenced as s
    left join routine_sequence as r
      on r.inspection_id = s.inspection_id
),

windowed as (
    select
        *,
        row_number() over w - 1                                         as n_prior_insp,
        min(inspection_date) over (partition by license_number)         as first_inspection_date,

        lag(n_violations) over w                                        as prev_n_violations,
        lag(n_critical) over w                                          as prev_n_critical,
        lag(n_major) over w                                             as prev_n_major,

        coalesce(sum(n_violations) over w_prior, 0)                     as prior_violations_total,
        coalesce(sum(n_critical) over w_prior, 0)                       as prior_critical_total,
        coalesce(sum(target) over w_prior, 0)                           as prior_target_total,
        coalesce(sum(if(result_code in ('HE_Hearing', 'HE_TSOP', 'HE_Closure', 'HE_VolClos'), 1, 0))
                 over w_prior, 0)                                       as prior_enforcement_count,

        coalesce(sum(n_violations) over w_365, 0)                       as violations_past_365d,
        coalesce(sum(n_critical) over w_365, 0)                         as critical_past_365d,
        coalesce(sum(n_major) over w_365, 0)                            as major_past_365d,

        last_value(if(is_routine, n_critical, null) ignore nulls) over w_prior     as last_routine_n_critical,
        last_value(if(is_routine, inspection_date, null) ignore nulls) over w_prior as last_routine_date,
        -- Wrapped in a struct so a NULL target on the last routine visit isn't skipped by IGNORE NULLS.
        last_value(if(is_routine, struct(prev_routine_target as v), null) ignore nulls) over w_prior
                                                                        as last_routine_prev
    from base
    window
        w as (partition by license_number order by inspection_date),
        w_prior as (
            partition by license_number order by inspection_date
            rows between unbounded preceding and 1 preceding
        ),
        w_365 as (
            partition by license_number order by unix_date(inspection_date)
            range between 365 preceding and 1 preceding
        )
),

history as (
    select
        inspection_id,
        license_number,
        inspection_date,
        is_scoring_row,
        is_routine,
        target,
        result_fail,
        n_major,
        n_critical,
        license_category,
        fda_code_era,
        extract(month from inspection_date)                             as month,
        last_routine_n_critical,
        prior_violations_total,
        date_diff(inspection_date, first_inspection_date, day)          as days_since_first_insp,
        days_since_prev,
        prev_n_violations,
        date_diff(inspection_date, last_routine_date, day)              as days_since_last_routine,
        violations_past_365d,
        prior_target_total / nullif(n_prior_insp, 0)                    as prior_critical_rate,
        prev_n_critical,
        critical_past_365d,
        n_prior_insp,
        cast(prev_result_fail as int64)                                 as prev_result_fail,
        prior_critical_total,
        prev_n_major,
        major_past_365d,
        cast(last_routine_n_critical > 0 as int64)                      as last_routine_had_critical,
        last_routine_prev.v                                             as prev2_routine_target,
        prior_enforcement_count,
        cast(prev_inspection_date > last_routine_date as int64)         as had_followup_since_last_routine
    from windowed
),

-- ---------------------------------------------------------------------------------------------------------
-- 2. Area signals within 250 m (from int_inspection_area_signals.sql)
-- Problems near a restaurant (rodent complaints, pest findings next door) may show risk before its own record
-- does. Each is counted over a window that ends the day BEFORE the inspection.
-- Spatial joins run on establishment points first (about 9k points, so BigQuery can use its spatial join),
-- and the date windows are applied afterwards with plain equality joins.
-- ---------------------------------------------------------------------------------------------------------

establishments as (
    select license_number, st_geogpoint(longitude, latitude) as point
    from `{project}.{marts}.dim_establishment`
    where latitude is not null and longitude is not null
),

-- Food-safety 311 cases: pests (rodents, infestations, rat bites) and the other direct food-safety themes.
-- Trash is left out: it is mostly dumpsters and dilutes the signal.
cases as (
    select
        opened_date,
        point,
        food_safety_theme = 'pests'                                     as is_pest,
        food_safety_theme != 'pests'                                    as is_other_food_safety
    from `{project}.{intermediate}.int_311_geo`
    where is_food_safety
      and food_safety_theme != 'trash'
),

-- 311 coverage starts at the first case on file; before (start + window) a 0 would mean "no data", so NULL.
coverage as (
    select
        (select min(opened_date)
         from `{project}.{intermediate}.int_311_geo` where is_food_safety)  as first_311_date,
        (select min(inspection_date) from real_inspections)                as first_inspection_date
),

-- Inspections where any pest item was cited, at any severity (pest items are almost never rated ***).
pest_inspections as (
    select distinct license_number, inspection_date
    from `{project}.{marts}.fct_violations`
    where regexp_contains(
        lower(violation_description),
        r'insects rodents animals|controlling pests|dead or trapped|rodent bait|insect control|tracking powders|pesticide'
    )
),

-- 2a. 311 cases near each establishment, then counted per inspection over the prior 90 / 365 days.
establishment_cases as (
    select e.license_number, c.opened_date, c.is_pest, c.is_other_food_safety
    from establishments as e
    join cases as c
      on st_dwithin(e.point, c.point, 250)
),

case_counts as (
    select
        h.inspection_id,
        countif(ec.is_pest and ec.opened_date >= date_sub(h.inspection_date, interval 90 day))   as pest_311_90d,
        countif(ec.is_pest)                                                                      as pest_311_365d,
        countif(ec.is_other_food_safety
                and ec.opened_date >= date_sub(h.inspection_date, interval 90 day))              as food_safety_311_90d
    from history as h
    join establishment_cases as ec
      on ec.license_number = h.license_number
     and ec.opened_date < h.inspection_date
     and ec.opened_date >= date_sub(h.inspection_date, interval 365 day)
    group by h.inspection_id
),

-- 2b. Real inspections at OTHER establishments within 250 m. Only real rows: a scoring row is not an
-- inspection that happened, and it is dated after every real one anyway.
neighbor_pairs as (
    select a.license_number, b.license_number as neighbor_license
    from establishments as a
    join establishments as b
      on st_dwithin(a.point, b.point, 250)
     and a.license_number != b.license_number
),

neighbor_inspections as (
    select
        np.license_number,
        ni.inspection_date,
        ni.is_routine,
        ni.target,
        pi.license_number is not null                                   as found_pests
    from neighbor_pairs as np
    join real_inspections as ni
      on ni.license_number = np.neighbor_license
    left join pest_inspections as pi
      on pi.license_number = ni.license_number
     and pi.inspection_date = ni.inspection_date
),

neighbor_counts as (
    select
        h.inspection_id,
        countif(nb.is_routine)                                          as nearby_routine_inspections,
        countif(nb.is_routine and nb.target = 1)                        as nearby_critical_inspections,
        countif(nb.found_pests)                                         as nearby_pest_inspections
    from history as h
    join neighbor_inspections as nb
      on nb.license_number = h.license_number
     and nb.inspection_date < h.inspection_date
     and nb.inspection_date >= date_sub(h.inspection_date, interval 365 day)
    group by h.inspection_id
)

-- ---------------------------------------------------------------------------------------------------------
-- 3. Put it together
-- ---------------------------------------------------------------------------------------------------------
select
    h.*,
    -- Neighborhood is where the establishment is, not a snapshot of its status, so it is safe as a feature.
    coalesce(d.neighborhood, 'Unknown')                                 as neighborhood,
    cast(e.license_number is not null as int64)                         as has_location,

    case when e.license_number is null
           or h.inspection_date < date_add(cv.first_311_date, interval 90 day) then null
         else coalesce(cc.pest_311_90d, 0) end                          as pest_311_250m_90d,
    case when e.license_number is null
           or h.inspection_date < date_add(cv.first_311_date, interval 365 day) then null
         else coalesce(cc.pest_311_365d, 0) end                         as pest_311_250m_365d,
    case when e.license_number is null
           or h.inspection_date < date_add(cv.first_311_date, interval 90 day) then null
         else coalesce(cc.food_safety_311_90d, 0) end                   as food_safety_311_250m_90d,

    -- Same rule for neighbor inspections: the first year of inspection data has no full 365-day window.
    case when e.license_number is null
           or h.inspection_date < date_add(cv.first_inspection_date, interval 365 day) then null
         else coalesce(nc.nearby_routine_inspections, 0) end            as nearby_routine_inspections_250m_365d,
    case when h.inspection_date < date_add(cv.first_inspection_date, interval 365 day) then null
         -- NULL when there were no routine neighbor visits: a rate of 0/0 is unknown, not 0
         else safe_divide(nc.nearby_critical_inspections, nc.nearby_routine_inspections) end
                                                                        as nearby_critical_rate_250m_365d,
    case when e.license_number is null
           or h.inspection_date < date_add(cv.first_inspection_date, interval 365 day) then null
         else coalesce(nc.nearby_pest_inspections, 0) end               as nearby_pest_inspections_250m_365d
from history as h
cross join coverage as cv
left join `{project}.{marts}.dim_establishment` as d
  on d.license_number = h.license_number
left join establishments as e
  on e.license_number = h.license_number
left join case_counts as cc
  on cc.inspection_id = h.inspection_id
left join neighbor_counts as nc
  on nc.inspection_id = h.inspection_id
