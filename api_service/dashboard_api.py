"""
Account/dashboard_api.py
Sends the mandatory fields after every workflow status change.
"""
import traceback
import json
from datetime import date
from functools import wraps

import requests

from Account.db_utils import callproc
from Account.models import service_master, StatusApiLog, CustomUser
from CSH.encryption import decrypt_parameter
from ContractRegistration.models import (
    application_form as contract_application_form,
    workflow_details as contract_workflow_details,
)
from DrainageConnection.models import (
    application_form as drainage_application_form,
    workflow_details as drainage_workflow_details,
)
from Masters.models import Log, service_matrix, status_master
from ProductApproval.models import (
    application_form as product_application_form,
    workflow_details as product_workflow_details,
)
from TreeCutting.models import (
    application_form as tree_cutting_application_form,
    workflow_details as tree_cutting_workflow_details,
)
from TreeTrimming.models import (
    application_form as tree_trimming_application_form,
    workflow_details as tree_trimming_workflow_details,
)

STATUS_API_URL = "http://202.191.151.17:50000/RESTAdapter/ZBAPI_INTERFACE"
STATUS_API_USERNAME = "pisuper"
STATUS_API_PASSWORD = "Welcome@123"

# Service ID: (application form model, workflow model)
SERVICE_MODELS = {
    "1": (drainage_application_form, drainage_workflow_details),
    "2": (tree_cutting_application_form, tree_cutting_workflow_details),
    "3": (tree_trimming_application_form, tree_trimming_workflow_details),
    "4": (contract_application_form, contract_workflow_details),
    "5": (product_application_form, product_workflow_details),
}

NODE = "Head Office"

# Department by service name (compared in lower case)
DEPARTMENTS = {
    "drainage connection": "Engineering",
    "product approval": "Engineering",
    "contractor registration": "Engineering",
    "tree cutting": "Horticulture",
    "tree trimming": "Horticulture",
}


def get_status_name(wf):
    name = (
        status_master.objects.using(wf._state.db)
        .filter(status_id=wf.status_id)
        .values_list("status_name", flat=True)
        .first()
    )
    return (name or "").strip()

def get_sla_days(service_id, wf, form):
    matrices = service_matrix.objects.using(str(service_id)).filter(level=wf.level)
    matrix = None

    if str(service_id) == "4":
        contractor_type = form.contractor_type.strip() if form and form.contractor_type else ""
        if not contractor_type:
            return None
        matrices = matrices.filter(
            service_type__istartswith=contractor_type.split()[0]
        )
        matrix = matrices.first()
    elif str(service_id) == "5":
        product_type_service = form.product_type_service if form else None
        matrix = matrices.filter(service_type=product_type_service).first()
        if matrix is None:
            matrix = matrices.first()
    else:
        matrix = matrices.first()

    if matrix is None or not matrix.timeline:
        return None

    try:
        return int(matrix.timeline)
    except (TypeError, ValueError):
        Log.objects.using(str(service_id)).create(
            log_text=(
                f"Status API skipped: invalid timeline '{matrix.timeline}' "
                f"for service {service_id}, level {wf.level}"
            )
        )
        return None


def build_payload(wf, service_id, application_form_model):
    service = service_master.objects.using("default").filter(ser_id=service_id).first()
    name = (service.ser_name or "").strip() if service else ""
    form = application_form_model.objects.using(str(service_id)).filter(
        request_no=wf.request_no
    ).first()
    created = form.created_at if form else None
    status_name = get_status_name(wf)
    sla_days = get_sla_days(service_id, wf, form)
    sla_status = ""
    if created and sla_days is not None:
        days_taken = (date.today() - created.date()).days
        # CONFIRM the wording and whether holidays are excluded
        sla_status = "WITHIN LIMIT" if days_taken <= sla_days else "BEYOND LIMIT"

    payload = {
        "DATA-F1": "073",
        "DATA-F16": str(wf.request_no)[:15],
        "DATA-F36": DEPARTMENTS.get(name.lower(), ""),
        "DATA-F2": str(service_id)[:10],
        "DATA-F46": name[:50],
        "DATA-F3": created.strftime("%d.%m.%Y") if created else "",
        "DATA-F4": status_name,
        "DATA-F31": NODE,
        "DATA-F32": "" if sla_days is None else str(sla_days),
        "DATA-F33": sla_status,
    }

    # Completion details, sent only at the final status
    if status_name.lower() == "issue certificate":
        user_id = str(wf.send_forward or "").strip()
        employee = None
        if user_id.isdigit():
            employee = CustomUser.objects.using("default").filter(id=user_id).first()

        payload["DATA-F11"] = wf.updated_at.strftime("%d.%m.%Y") if wf.updated_at else ""
        payload["DATA-F12"] = (employee.email or "").strip() if employee else ""
        payload["DATA-F44"] = (employee.full_name or "").strip() if employee else ""

    return payload


def send_status(wf, service_db):
    entry = StatusApiLog(request_no=str(wf.request_no), service_id=str(service_db))

    def save(outcome, error=""):
        entry.outcome, entry.error = outcome, error
        entry.save(using="default")
        return entry

    models = SERVICE_MODELS.get(str(service_db))
    if models is None:
        return save("SKIPPED", f"No models for service id '{service_db}'")

    try:
        payload = build_payload(wf, int(service_db), models[0])
        missing = [key for key, value in payload.items() if not value]
        if missing:
            entry.request_body = json.dumps(payload)
            return save("SKIPPED", f"Empty fields: {missing}")

        body = {"DATA": {"item": {f"F{n}": payload.get(f"DATA-F{n}", "") for n in range(1, 51)}}}
        entry.request_body = json.dumps(body)

        response = requests.post(
            STATUS_API_URL,
            json=body,
            auth=(STATUS_API_USERNAME, STATUS_API_PASSWORD),
            timeout=20,
        )
        # Store these first, so error responses are kept too
        entry.http_status = response.status_code
        entry.response_body = response.text

        response.raise_for_status()
        msg = response.json()["MSG"]["item"]
        return save("SUCCESS" if msg.get("ZMSG_TYPE") == "01" else "REJECTED")
    except Exception as e:
        return save("FAILED", f"{type(e).__name__}: {e}")


def _snapshot(workflow_model, wf_id, service_db):
    return (
        workflow_model.objects.using(str(service_db))
        .filter(id=wf_id)
        .values_list("status_id", "level")
        .first()
    )


def notify_status_change(view):
    """Calls the API whenever the view changes the workflow status or level."""
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        wf_id, before = None, None
        service_db = request.session.get("service_db")
        models = SERVICE_MODELS.get(str(service_db))
        raw = request.POST.get("wf_id") or request.GET.get("wf")
        print(f"[STATUS API] {request.method} {request.path} service_db={service_db!r} has_wf={bool(raw)}", flush=True)
        try:
            if raw and request.user.is_authenticated and models:
                wf_id = decrypt_parameter(raw)
                before = _snapshot(models[1], wf_id, service_db)
        except Exception as e:
            print(f"[STATUS API] pre-check failed: {e!r}", flush=True)

        response = view(request, *args, **kwargs)

        try:
            if before:
                after = _snapshot(models[1], wf_id, service_db)
                print(f"[STATUS API] wf={wf_id} before={before} after={after}", flush=True)
                if after != before:
                    log = send_status(models[1].objects.using(str(service_db)).get(id=wf_id), service_db)
                    print(f"[STATUS API] {log.outcome} {log.error}", flush=True)
        except Exception as e:
            print(f"[STATUS API] failed: {e!r}", flush=True)
            fun = traceback.extract_tb(e.__traceback__)[-1].name
            callproc("stp_error_log", [fun, str(e), request.user.id])

        return response

    return wrapper