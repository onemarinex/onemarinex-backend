"""One organization branding resolution for workspace and future report consumers."""
import base64


def resolve_welfare_branding(organization, profile):
    return {"organization_id": organization.id,
            "name": profile.display_name if profile and profile.display_name else organization.legal_name,
            "legal_name": organization.legal_name,
            "logo": "data:image/png;base64," + base64.b64encode(profile.logo_png).decode() if profile and profile.logo_png else None}
