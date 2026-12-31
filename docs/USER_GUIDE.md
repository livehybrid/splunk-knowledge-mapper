# Knowledge Mapper User Guide

This guide explains how to show your own data in Knowledge Mapper. Only admins can change the app's lookups, lookup definitions and macros; every user can read them.

## How the app gets its data

The pages call two search macros, both defined in the app:

| Macro | What it returns |
|---|---|
| `get_unique_entities` | one row per entity: `entityId`, `name`, `entityType`, `description` |
| `get_relationships_for_nodes(node_filter)` | the relationships touching the given entities, built on `knowledge_graph_join` |

`knowledge_graph_join` returns one row per relationship: `id`, `source`, `target`, `label`, `isAnomaly` (`"true"` or `"false"`), `details`, plus `source_name`, `source_type`, `source_description`, `target_name`, `target_type` and `target_description` for its two ends.

By default both read the lookup definitions `entities_lookup` and `relationships_lookup`, which point at the sample files `entities.csv` and `relationships.csv`.

## Option 1: your own lookup files (simplest)

Follow "Customizing Data" in the [README](../README.md): upload your files under new names, then repoint `entities_lookup` and `relationships_lookup`. Do not overwrite the sample files in the app's `lookups/` folder, because every upgrade puts the samples back.

## Option 2: live searches

Edit the macros in **Settings > Advanced search > Search macros**, with the app filter set to **knowledge-mapper**.

1.  **`get_unique_entities`:** replace its definition with a search that returns `entityId`, `name`, `entityType` and `description`.
2.  **`knowledge_graph_join`:** replace its definition with a search that returns the relationship fields listed above. Leave `get_relationships_for_nodes` as it is: it filters what `knowledge_graph_join` returns.

Edits made in Splunk Web are saved in the app's `local/macros.conf`, so upgrades keep them.

`get_relationships_for_nodes` filters with `where`, so ids are matched case-sensitively, as the lookups and the pages treat them.

### Example: relationships from the Authentication data model

```
| tstats `summariesonly` count from datamodel=Authentication by Authentication.user Authentication.dest Authentication.action
| rename Authentication.* as *
| eval source=user, target=dest, label=action, id=source."-".target."-".label
| eval isAnomaly=if(action="failure", "true", "false"), details="{}"
| eval source_name=source, source_type="user", source_description="{}"
| eval target_name=target, target_type="host", target_description="{}"
| table id, source, target, label, isAnomaly, details, source_name, source_type, source_description, target_name, target_type, target_description
```

A matching `get_unique_entities` would list every `user` and `dest` once, with `entityType` set to `user` or `host`.
