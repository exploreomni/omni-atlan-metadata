# Generated from contract/app.pkl via contract-toolkit. DO NOT EDIT.
# Regenerate with: pkl eval -m . contract/app.pkl
from application_sdk.testing.e2e import BaseE2ETest


class OmniAppGeneratedE2EBase(BaseE2ETest):
    connector_short_name = "omni-app"
    argo_package_name = "@omni/omni"
    argo_template_name = "atlan-omni-app"
    app_service_url = "http://omni-app.omni-app-app.svc.cluster.local"
    connection_type = "omni"
    connection_category = "bi"
