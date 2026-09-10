# Synthetic demo data

`sample_cases.json` is entirely synthetic and was written for this public portfolio repository. It contains exactly eight illustrative cases, two reusable recipes, and two project guides. It contains no copied chat messages, real message IDs, user names, client names, internal schemas, vendor documentation, or production values.

The public source types are deliberately explicit:

- `synthetic_case` — an invented BI/data-engineering scenario;
- `synthetic_recipe` — an invented reusable verification or release pattern;
- `project_guidance` — documentation of this demo's own contracts, never PIX BI documentation.

Every record carries `extra.synthetic=true`, `evidence_level=illustrative`, and `review_status=synthetic_tested`. Here, `synthetic_tested` means that the fixture was checked for schema validity and domain plausibility; it is not proof that a vendor feature exists or that a rule has been validated on production data. Consequently, synthetic domain records use only `likely` or `unverified`, never `confirmed`.

QlikView expressions are included only to make the source semantics concrete. Target-platform syntax is intentionally omitted unless it can be tied to versioned vendor evidence. In particular, the dataset does not claim a PIX BI equivalent for Set Analysis, AGGR, sort-by-column, RLS, or any other feature. The record scoped to `demo-1.0` and fixed in `demo-1.1` uses fictional labels solely to exercise the version-aware data contract; those labels are not PIX BI releases.

The domain wording was cross-checked against these public Qlik references without copying their content:

- [Set modifiers](https://help.qlik.com/en-US/qlikview/September2025/Subsystems/Client/Content/QV_QlikView/ChartFunctions/SetAnalysis/set-modifiers.htm)
- [Aggr](https://help.qlik.com/en-US/qlikview/May2024/Subsystems/Client/Content/QV_QlikView/ChartFunctions/aggr.htm)
- [MonthName](https://help.qlik.com/en-US/qlikview/September2025/Subsystems/Client/Content/QV_QlikView/Scripting/DateAndTimeFunctions/monthname.htm)
- [Synthetic keys](https://help.qlik.com/en-US/qlikview/May2024/Subsystems/Client/Content/QV_QlikView/Scripting/synthetic-keys.htm) and [circular references](https://help.qlik.com/en-US/qlikview/May2024/Subsystems/Client/Content/QV_QlikView/LoadData/understand-circular-references.htm)
- [Incremental QVD loading](https://help.qlik.com/en-US/qlikview/May2024/Subsystems/Client/Content/QV_QlikView/QVD_Incremental.htm)

The file demonstrates the knowledge-record contract and supports a reproducible local demo. It must not be interpreted as official QlikView or PIX BI documentation or as production migration advice without an acceptance test on the reader's own model and platform version.
