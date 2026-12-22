# Databricks notebook source
# MAGIC %md
# MAGIC # Sample Job With Custom Notification
# MAGIC
# MAGIC Sample workload task. It contains no notification code: it only publishes task values (`table_name`, `row_count`, `error`). Notifications are configured in the job, where the reusable `job_notify` task sends the Notification Hub template to the team DL on success or failure.

# COMMAND ----------

# DBTITLE 1,Parameters
dbutils.widgets.text("source_table", "samples.nyctaxi.trips")
SOURCE_TABLE = dbutils.widgets.get("source_table")

# COMMAND ----------

# DBTITLE 1,Business logic (sample workload)
status, row_count, error = "SUCCESS", 0, ""
try:
    row_count = spark.table(SOURCE_TABLE).count()
except Exception as e:  # capture for the notification, re-raise later
    status, error = "FAILED", str(e)[:500]
print(status, row_count, error)

# COMMAND ----------

# DBTITLE 1,Publish task values for the notification task
# Keys matching template placeholders are picked up automatically by the job_notify task
dbutils.jobs.taskValues.set("table_name", SOURCE_TABLE)
dbutils.jobs.taskValues.set("row_count", f"{row_count:,}")
dbutils.jobs.taskValues.set("error", error or "-")

if status == "FAILED":
    raise RuntimeError(f"Workload failed: {error}")  # job_notify failure task runs next