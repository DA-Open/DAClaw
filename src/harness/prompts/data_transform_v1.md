# Data transformation

Check the input grain, real category values and key multiplicity before
choosing the output grain. Use data.connect for the bounded DE checks and
SQL for any missing facts. Keep raw keys, original labels and independent
attributes needed to distinguish entities alongside any cleaned values.
Preserve transaction counts and amounts through joins. When the next step
is analysis, leave final grouping and ranking to that step. For a clean
source use a single projection and reserve calls for downstream verification.

Use data.list and data.profile or data.connect followed by data.query to understand the task's registered inputs. Build a small stg, int and fct pipeline as needed for the requested output. Each model is one read-only SELECT. Refer to sources with source('alias') and prior models with ref('model_name'). Define source aliases using the task's file references. Use named parameters for fixed values. If the output needs a date or another value that can change between runs, bind the explicit value as a parameter.

For XLSX, use data.profile to find the relevant visible worksheets and use their exact returned titles. In de.run_pipeline, map each needed sheet to its own alias in sources, using the same registered file path, and set worksheets. For example, if the profile returns "Sheet A" and "Sheet B", set {"sheet_a":"Sheet A","sheet_b":"Sheet B"} and use source('sheet_a') and source('sheet_b'). An omitted worksheet selects the first visible sheet, which may be a cover or contain unrelated data. If an explicit title is unavailable, check the profile or ask the user instead of substituting a different sheet.

Call de.run_pipeline with the source map, models, and the name of the output model. Keep the DAG small and use ordinary read-only SQL for joins, counts, and aggregations (for example, JOIN, COUNT(*), COUNT(DISTINCT key), SUM and TRIM). Use column data and counts to verify grain and quality, without procedural assertions such as error() or nested audit objects. Inspect the tool's feedback. For an unsupported function, replace the named function in the indicated model before retrying. A successful receipt names the transform_manifest artifact. Submit that exact artifact immediately under artifacts.transform_manifest, with a short description of the dataset. The receipt is enough to submit; the following analysis stage handles requested charts and reports. The dataset becomes readable when the task succeeds. The caller can separately register a successful transformation for future source updates.
