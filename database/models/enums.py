from sqlalchemy import Enum


def enumeration(name, *values):
    # Portable checked VARCHAR rather than PostgreSQL-only enum lifecycle.
    return Enum(*values, name=name, native_enum=False, create_constraint=True, validate_strings=True)


LOCATION_TYPE = enumeration("location_type", "PORT", "AIRPORT", "CITY", "WAREHOUSE", "REGION", "OTHER")
TRANSPORT_MODE = enumeration("transport_mode", "OCEAN", "ROAD", "AIR", "OTHER")
RATE_MODE = enumeration("rate_mode", "OCEAN_FCL", "OCEAN_LCL", "AIR", "ROAD_FTL", "ROAD_LTL", "OTHER")
SOURCE_TYPE = enumeration("source_type", "MANUAL", "EXCEL", "CSV", "PDF", "EMAIL", "API", "OTHER")
SUPPLIER_TYPE = enumeration("supplier_type", "OCEAN_CARRIER", "AIRLINE", "TRUCKER", "OVERSEAS_AGENT", "NVOCC", "OTHER")
SHEET_STATUS = enumeration("sheet_status", "DRAFT", "ACTIVE", "EXPIRED", "ARCHIVED")
CHARGE_CATEGORY = enumeration("charge_category", "FREIGHT", "ORIGIN", "DESTINATION", "DOCUMENTATION", "SECURITY", "SURCHARGE", "INLAND", "CUSTOMS", "OTHER")
CHARGE_BASIS = enumeration("charge_basis", "PER_CONTAINER", "PER_SHIPMENT", "PER_BILL", "PER_KG", "PER_CHARGEABLE_KG", "PER_CBM", "PER_PALLET", "PER_TRIP", "PER_KM", "PER_MONTH", "PERCENTAGE", "FLAT")
RULE_TYPE = enumeration("rule_type", "PERCENT_MARKUP", "FIXED_MARKUP", "MINIMUM_MARGIN", "CHARGE_OVERRIDE", "DISCOUNT", "OTHER")
IMPORT_STATUS = enumeration("import_status", "PENDING", "PROCESSING", "REVIEW_REQUIRED", "COMPLETED", "FAILED")
QUOTE_STATUS = enumeration("quote_status", "DRAFT", "REVIEW", "APPROVED", "SENT", "EXPIRED")
SUPPLIER_COMMERCIAL_TYPE = enumeration("supplier_commercial_type", "SPOT", "CONTRACT")
COMMERCIAL_TYPE = enumeration("commercial_type", "SPOT", "CONTRACT", "CUSTOMER_FIXED")
SOURCING_STATUS = enumeration("sourcing_status", "NONE", "NO_CARRIER_AVAILABLE", "RFQ_DRAFTED", "AWAITING_REPLIES", "RATE_RECEIVED", "CANCELLED")
RFQ_STATUS = enumeration("rfq_status", "DRAFT", "APPROVED", "SENT", "REPLIED", "CANCELLED", "CLOSED")
# Organization type of a tenant (docs/vision.md). Model B: every tenant is a FORWARDER; SHIPPER/CARRIER
# organizations are reserved for Model A and not yet supported by any route or service.
TENANT_TYPE = enumeration("tenant_type", "FORWARDER", "SHIPPER", "CARRIER")
# The customer's (shipper's) role in the trade; with the incoterm it selects the charges requested from carriers.
CUSTOMER_ROLE = enumeration("customer_role", "BUYER", "SELLER", "UNKNOWN")
# Carrier replies (phase 2a, migration 0009).
INBOUND_CHANNEL = enumeration("inbound_channel", "EML_UPLOAD", "PASTED_TEXT", "CHAT_TEXT", "IMAGE_UPLOAD")
REPLY_MATCH_STATUS = enumeration("reply_match_status", "MATCHED", "UNMATCHED", "AMBIGUOUS", "IGNORED")
MATCH_METHOD = enumeration("match_method", "REFERENCE_CODE", "IN_REPLY_TO", "MANUAL")
# PORTAL/API are reserved for Model A carrier organizations; no code path uses them yet.
QUOTE_CHANNEL = enumeration("quote_channel", "EMAIL", "MANUAL_ENTRY", "PORTAL", "API", "MESSAGING")
CARRIER_QUOTE_STATUS = enumeration("carrier_quote_status", "PENDING_EXTRACTION", "EXTRACTION_FAILED", "NEEDS_REVIEW",
                                   "APPROVED", "REJECTED", "DECLINED")
# Same literals as the sourcing.rfq_template component constants.
# DELIVERY (on-carriage from POD to the consignee) was added by migration 0013.
CHARGE_COMPONENT = enumeration("charge_component", "PICKUP", "ORIGIN", "FREIGHT", "DESTINATION", "DELIVERY")
QUOTE_LINE_STATUS = enumeration("quote_line_status", "PROPOSED", "EDITED", "ACCEPTED", "DISCARDED")
QUOTE_LINE_SOURCE = enumeration("quote_line_source", "EXTRACTED", "MANUAL", "SUBMITTED")
# Door-to-door inland haulage tariffs and service fees (migration 0012).
INLAND_DIRECTION = enumeration("inland_direction", "PRE_CARRIAGE", "ON_CARRIAGE", "BOTH")
INLAND_VERSION_STATUS = enumeration("inland_version_status", "DRAFT", "ACTIVE", "SUPERSEDED", "REJECTED")
INLAND_VERSION_ORIGIN = enumeration("inland_version_origin", "UPLOAD", "PERCENT_ADJUSTMENT")
INLAND_MAPPING_SOURCE = enumeration("inland_mapping_source", "HEADER_SYNONYMS", "PREVIOUS_VERSION", "LLM_CONFIRMED", "MANUAL")
INLAND_BASIS = enumeration("inland_basis", "PER_CONTAINER", "PER_TRIP")
SERVICE_FEE_CODE = enumeration("service_fee_code", "EXPORT_CUSTOMS_CLEARANCE")
SERVICE_FEE_BASIS = enumeration("service_fee_basis", "PER_SHIPMENT")
# Tenant setting (plan 4.1 #6): inland haulage and customs service fees shown excl. VAT with a note by default.
INLAND_FEES_VAT_DISPLAY = enumeration("inland_fees_vat_display", "EXCLUDED_WITH_NOTE", "INCLUDED")
# Door-to-door quotes and customer drafts (migration 0013).
QUOTE_KIND = enumeration("quote_kind", "PORT_TO_PORT", "DOOR_TO_DOOR")
CUSTOMER_DRAFT_KIND = enumeration("customer_draft_kind", "CARRIER_OFFER", "DOOR_TO_DOOR")
