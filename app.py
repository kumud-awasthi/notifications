"""Notification Hub - team-scoped email notification templates for Databricks jobs."""

import html
import os
import re

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

import backend as be

CLIENT_PATH = os.environ.get(
    "NF_CLIENT_PATH", "/Workspace/Users/ka001115683@techm365demo.onmicrosoft.com/notification_framework")

st.set_page_config(page_title="Notification Hub", layout="wide")

# ------------------------------------------------------------------ identity
headers = st.context.headers
email = headers.get("X-Forwarded-Email") or headers.get("X-Forwarded-Preferred-Username") or ""
if not email:
    st.error("Could not determine your identity (X-Forwarded-Email header missing).")
    st.stop()

try:
    groups = be.load_user_groups(email, headers.get("X-Forwarded-Access-Token"))
    admin = be.is_admin(email)
    my_teams = be.list_teams_for(email)
except Exception as e:  # noqa: BLE001
    st.error(f"Failed to load registry: {e}")
    st.stop()

team_names = [t["team_name"] for t in my_teams]

st.title("Notification Hub")
st.caption(f"Signed in as **{email}**" + (" (admin)" if admin else "") + f" | Registry: `{be.REGISTRY}`")

tab_teams, tab_tpl, tab_use, tab_log = st.tabs(["Teams", "Templates", "Use in notebooks", "Send log"])

# ------------------------------------------------------------------ teams
with tab_teams:
    st.subheader("Your teams")
    if my_teams:
        st.dataframe(pd.DataFrame(my_teams), use_container_width=True, hide_index=True)
    else:
        st.info("You do not belong to any registered team yet. Register one below.")

    st.subheader("Register a team")
    st.caption("A team is bound to a workspace or account group (e.g. synced from Entra ID). Only members of "
               "that group (and admins) can manage or use the team's templates. All emails are sent from the "
               "shared job-communications mailbox to the team DL.")
    with st.form("register_team", clear_on_submit=True):
        c1, c2 = st.columns(2)
        new_team = c1.text_input("Team name", placeholder="data_eng")
        group_opts = sorted(groups) if not admin else []
        if group_opts:
            new_group = c2.selectbox("Owning group (you are a member of)", group_opts)
        else:
            new_group = c2.text_input("Owning group name")
        new_dl = st.text_input("Team DL (receives notifications)", placeholder="dl-data-eng@company.com")
        new_desc = st.text_input("Description")
        if st.form_submit_button("Register team", type="primary"):
            try:
                be.register_team(new_team, new_group, new_desc, email, new_dl)
                st.success(f"Team '{new_team.strip().lower()}' registered for group '{new_group}'.")
                st.rerun()
            except Exception as e:  # noqa: BLE001
                st.error(str(e))

    if my_teams:
        st.subheader("Update team DL")
        with st.form("team_dl_form"):
            t_pick = st.selectbox("Team", team_names, key="dl_team")
            cur_dl = next((t.get("team_dl") or "" for t in my_teams if t["team_name"] == t_pick), "")
            t_dl = st.text_input("Team DL", value=cur_dl)
            if st.form_submit_button("Save DL"):
                try:
                    be.update_team_dl(t_pick, t_dl, email)
                    st.success("Team DL updated. Existing templates keep their own To/Cc; edit them to change.")
                except Exception as e:  # noqa: BLE001
                    st.error(str(e))

# ------------------------------------------------------------------ templates
with tab_tpl:
    if not team_names:
        st.info("Register or join a team first.")
    else:
        templates = be.list_templates(team_names)
        st.subheader("Registered templates")
        if templates:
            df = pd.DataFrame(templates)[["template_id", "team_name", "delivery_method", "to_dl", "cc_dl",
                                          "notification_destination_id", "is_active", "version",
                                          "updated_by", "updated_at"]]
            st.dataframe(df, use_container_width=True, hide_index=True)
        else:
            st.caption("No templates yet.")

        st.subheader("Create or edit a template")
        existing_ids = ["<new template>"] + [t["template_id"] for t in templates]
        pick = st.selectbox("Template", existing_ids)
        cur = next((t for t in templates if t["template_id"] == pick), {})

        default_body = ("<h3>{{job_name}} finished with status {{status}}</h3>\n"
                        "<p>Table <b>{{table_name}}</b> loaded {{row_count}} rows.</p>\n"
                        "<p>Job {{job_id}} / run {{run_id}} at {{sent_at}}</p>")
        with st.form("template_form"):
            c1, c2, c3 = st.columns(3)
            team = c1.selectbox("Team", team_names,
                                index=team_names.index(cur["team_name"]) if cur else 0, disabled=bool(cur))
            tname = c2.text_input("Template name", value=cur.get("template_name", ""), disabled=bool(cur),
                                  placeholder="daily_load_summary")
            method = c3.selectbox("Delivery method", ["SMTP", "GRAPH"],
                                  index=["SMTP", "GRAPH"].index(cur.get("delivery_method", "SMTP")))
            descr = st.text_input("Description", value=cur.get("description") or "")
            team_dl_default = next((t.get("team_dl") or "" for t in my_teams
                                    if t["team_name"] == (cur.get("team_name") or team)), "")
            c4, c5 = st.columns(2)
            to_dl = c4.text_input("Destination DL(s) - To (defaults to team DL)",
                                  value=cur.get("to_dl") or team_dl_default, placeholder="dl-data-eng@company.com")
            cc_dl = c5.text_input("Cc (optional)", value=cur.get("cc_dl") or "")
            st.caption("Sender: shared job-communications mailbox (configured by the platform team).")
            subj = st.text_input("Subject", value=cur.get("subject_template", "[{{status}}] {{job_name}} - {{table_name}}"))
            body = st.text_area("HTML body (use {{placeholder}})", value=cur.get("body_template", default_body), height=200)
            c7, c8 = st.columns(2)
            active = c7.checkbox("Active", value=bool(cur.get("is_active", True)))
            sync = c8.checkbox("Sync Databricks job notification destination for this DL", value=True)
            submitted = st.form_submit_button("Save template", type="primary")

        if submitted:
            try:
                res = be.upsert_template({
                    "team_name": cur.get("team_name", team), "template_name": cur.get("template_name", tname),
                    "description": descr, "subject_template": subj, "body_template": body,
                    "delivery_method": method, "to_dl": to_dl, "cc_dl": cc_dl,
                    "is_active": active, "sync_destination": sync}, email)
                st.success(f"Saved `{res['template_id']}`. Notification destination id: "
                           f"`{res['notification_destination_id'] or 'n/a'}`")
                if res["warning"]:
                    st.warning(res["warning"])
            except Exception as e:  # noqa: BLE001
                st.error(str(e))

        st.subheader("Preview")
        params = be.placeholders(subj, body)
        st.caption("Placeholders: " + (", ".join(f"`{p}`" for p in params) or "none") +
                   " (job_id, run_id, sent_at are filled automatically)")
        sample = {p: f"<{p}>" for p in params}
        rendered_subj = re.sub(be.PLACEHOLDER_RE, lambda m: sample[m.group(1)], subj)
        rendered_body = re.sub(be.PLACEHOLDER_RE, lambda m: html.escape(sample[m.group(1)]), body)
        st.markdown(f"**Subject:** {html.escape(rendered_subj)}")
        components.html(rendered_body, height=220, scrolling=True)

        if cur:
            label = "Deactivate" if cur.get("is_active") else "Activate"
            if st.button(f"{label} {cur['template_id']}"):
                try:
                    be.set_template_active(cur["template_id"], not cur.get("is_active"), email)
                    st.rerun()
                except Exception as e:  # noqa: BLE001
                    st.error(str(e))

# ------------------------------------------------------------------ usage
with tab_use:
    templates = be.list_templates(team_names) if team_names else []
    if not templates:
        st.info("Create a template to see its usage snippet.")
    else:
        pick = st.selectbox("Template", [t["template_id"] for t in templates], key="use_pick")
        t = next(x for x in templates if x["template_id"] == pick)
        params = [p for p in be.placeholders(t["subject_template"], t["body_template"])
                  if p not in be.RESERVED_PARAMS]
        param_lines = ",\n        ".join(f'"{p}": ...' for p in params)
        st.markdown("**1. Send a custom notification from a notebook task**")
        st.code(f'''import sys
sys.path.append("{CLIENT_PATH}")
from notification_client import NotificationClient

job_id = dbutils.widgets.get("job_id")   # task parameter {{{{job.id}}}}
run_id = dbutils.widgets.get("run_id")   # task parameter {{{{job.run_id}}}}

NotificationClient(spark, dbutils).send(
    "{pick}",
    params={{
        {param_lines}
    }},
    job_id=job_id, run_id=run_id)''', language="python")
        st.markdown("**2. Standard job success/failure alerts to the same DL**")
        if t["notification_destination_id"]:
            st.code(f'''"webhook_notifications": {{
  "on_failure": [{{"id": "{t['notification_destination_id']}"}}],
  "on_success": [{{"id": "{t['notification_destination_id']}"}}]
}}''', language="json")
            st.caption("Or pick the destination `nf-" + pick + "` under Job > Notifications > System notifications.")
        else:
            st.warning("No notification destination synced for this template yet.")

# ------------------------------------------------------------------ log
with tab_log:
    rows = be.recent_sends(team_names)
    if rows:
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
    else:
        st.caption("No notifications sent yet.")
