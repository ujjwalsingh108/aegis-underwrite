"""
src/ui/dashboard.py
Gradio underwriter console for the Aegis Underwriting API.

Run:  AEGIS_API_URL=https://<workspace>--aegis-underwrite-web-endpoint.modal.run \
      AEGIS_API_KEY=<underwriter key> python -m src.ui.dashboard
"""

import os

import gradio as gr

API_BASE_URL = os.environ.get("AEGIS_API_URL", "http://127.0.0.1:8000").rstrip("/")


def analyze_risk(
    applicant_id, entity_type, loan_amount, stated_inc, verified_inc, debt, reserves,
    kyc_score, tampering_score, sanctions_hit, flags_text,
):
    return "UNAVAILABLE", "N/A", "N/A", "Use the case workflow API for underwriting.", "", {}


with gr.Blocks(theme=gr.themes.Soft(primary_hue="slate"), title="Aegis Underwriting") as demo:
    gr.Markdown("# Aegis Copilot: Automated Underwriting")
    gr.Markdown(f"Connected to `{API_BASE_URL}`")
    gr.Markdown("The legacy dashboard cannot submit case evidence. Use the case workflow API.")

    with gr.Row():
        with gr.Column(scale=1):
            gr.Markdown("### Applicant Data")
            app_id = gr.Textbox(label="Applicant ID", value="APP-PROD-001")
            entity = gr.Dropdown(["INDIVIDUAL", "LLC", "CORP", "TRUST"], value="INDIVIDUAL",
                                 label="Entity Type")
            loan_amount = gr.Number(label="Requested Loan Amount (INR)", value=250000.0)
            stated_inc = gr.Number(label="Stated Monthly Income (INR)", value=60000.0)
            verified_inc = gr.Number(label="Verified Monthly Income (INR)", value=60000.0)
            debt = gr.Number(label="Total Monthly Debt (INR)", value=25000.0)
            reserves = gr.Number(label="Liquid Reserves (INR)", value=180000.0)
            gr.Markdown("### Verification Results")
            kyc = gr.Slider(0, 1, value=0.97, step=0.01, label="KYC Confidence Score")
            tampering = gr.Slider(0, 1, value=0.02, step=0.01, label="Document Tampering Score")
            sanctions = gr.Checkbox(label="PEP / Sanctions Hit", value=False)
            flags = gr.Textbox(label="Anomaly Flags (comma-separated)",
                               placeholder="e.g. Missing tax transcript")
            submit_btn = gr.Button("Generate Risk Memo", variant="primary", interactive=False)

        with gr.Column(scale=2):
            gr.Markdown("### Underwriting Decision")
            with gr.Row():
                out_decision = gr.Textbox(label="Final Decision", scale=1)
                out_dti = gr.Textbox(label="Calculated DTI", scale=1)
                out_runway = gr.Textbox(label="Liquidity Runway", scale=1)
            with gr.Row():
                out_breaches = gr.Textbox(label="Reasons & Policy Breaches", lines=6, scale=1)
                out_factors = gr.Textbox(label="Key Risk Factors", lines=6, scale=1)
            with gr.Accordion("Raw Decision Record", open=False):
                out_json = gr.JSON()

    submit_btn.click(
        fn=analyze_risk,
        inputs=[app_id, entity, loan_amount, stated_inc, verified_inc, debt, reserves,
                kyc, tampering, sanctions, flags],
        outputs=[out_decision, out_dti, out_runway, out_breaches, out_factors, out_json],
    )


if __name__ == "__main__":
    demo.launch()
