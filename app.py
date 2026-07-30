from flask import Flask, render_template, request, Response, abort, send_file, url_for

import pandas as pd
import plotly.express as px

from search import (
    search_companies,
    get_company_by_number,
    get_company_status_counts,
    get_companies_by_sic_code,
    search_sic,
    load_sic_dropdowns,
    map_sic_text_to_code,
)

#from enrichment_script import enrich_companies

import csv
import requests
import os
import time
import random
import re
from waitress import serve
from io import StringIO
from datetime import datetime 


app = Flask(__name__)

# ✅ LOAD ONS DATA ONCE
ONS_DF = pd.read_csv(
    "data/ONS_Postcodes.csv",
    usecols=["PCDS", "LAT", "LONG", "RGN25CD"]
)
ONS_DF["PCDS"] = ONS_DF["PCDS"].str.strip().str.upper()


# ✅ LOAD REGIONS DATA ONCE
regions = pd.read_csv("data/Regions.csv")
regions["RGN25CD"] = regions["RGN25CD"].astype(str).str.strip()

@app.route("/", methods=["GET"])
def home():
    return render_template(
        "search.html",
        error="Please enter a company name."
    )


def clean_company_name(company_name):
    if not company_name:
        return ""

    company_name = re.sub(
        r'\b(LIMITED|LTD|PLC|LLP|LLC)\b',
        '',
        company_name,
        flags=re.IGNORECASE
    )

    company_name = re.sub(r'[.,()]', ' ', company_name)
    company_name = re.sub(r'\s+', ' ', company_name)

    return company_name.strip()


def clean_psc_name(name):
    prefixes = [
        "Mr", "Mrs", "Miss", "Ms",
        "Dr", "Prof", "Professor",
        "Sir", "Lady", "Lord",
        "Rev", "Reverend",
        "Hon", "The Hon",
        "Dame", "Mx"
    ]

    pattern = r'^(' + '|'.join(re.escape(p) for p in prefixes) + r')\.?\s+'
    return re.sub(pattern, '', name, flags=re.IGNORECASE).strip()

@app.route("/search", methods=["GET", "POST"])
def search():
    query = request.values.get("query", "").strip()

    if not query:
        return render_template(
            "search.html",
            error="Please enter a company name."
        )

    results = search_companies(query)

    return render_template(
        "results.html",
        query=query,
        results=results,
        error=None   # ✅ important
    )


@app.route("/company/<company_number>")
def company_details(company_number):
    company = get_company_by_number(company_number)
    if not company:
        abort(404)

    # Map SIC text → SIC code
    sic_texts = [
        company.get("SICCode.SicText_1"),
        company.get("SICCode.SicText_2"),
        company.get("SICCode.SicText_3"),
        company.get("SICCode.SicText_4"),
    ]

    sic_mappings = []
    for text in sic_texts:
        if text:
            code = map_sic_text_to_code(text)
            sic_mappings.append({"text": text, "code": code})

    return render_template(
        "company_details.html",
        company=company,
        sic_mappings=sic_mappings
    )


@app.route("/sic/<sic_code>")
def sic_companies(sic_code):
    # Pagination parameters
    page = int(request.args.get("page", 1))
    per_page = 20  # You can change this to 25, 100, etc.

    # Get all company numbers for this SIC
    all_companies = get_companies_by_sic_code(sic_code)
    total = len(all_companies)

    # Slice for pagination
    start = (page - 1) * per_page
    end = start + per_page
    companies = all_companies[start:end]

    # Load SIC info
    sic_info = search_sic(sic_code=sic_code)

    # Calculate pagination metadata
    total_pages = (total + per_page - 1) // per_page

    enrichment_status = None    

    return render_template(
        "sic_companies.html",
        sic_code=sic_code,
        sic_info=sic_info[0] if sic_info else None,
        companies=companies,
        page=page,
        total_pages=total_pages,
        total=total,
        per_page=per_page,
        enrichment_status=enrichment_status
    )


@app.route("/sic-search", methods=["GET", "POST"])
def sic_search():
    dropdowns = load_sic_dropdowns()

    selected = {
        "sic_code": "",
        "sic_description": "",
        "section": "",
        "section_description": ""
    }

    results = []

    if request.method == "POST":
        selected["sic_code"] = request.form.get("sic_code", "")
        selected["sic_description"] = request.form.get("sic_description", "")
        selected["section"] = request.form.get("section", "")
        selected["section_description"] = request.form.get("section_description", "")

        results = search_sic(
            sic_code=selected["sic_code"] or None,
            sic_description=selected["sic_description"] or None,
            section=selected["section"] or None,
            section_description=selected["section_description"] or None
        )

    return render_template(
        "sic_search.html",
        dropdowns=dropdowns,
        selected=selected,
        results=results
    )


@app.route("/sic/<sic_code>/export")
def export_sic_companies(sic_code):

    enrich = request.args.get("enrich") == "true"

    companies = get_companies_by_sic_code(sic_code)

    sic_info = search_sic(sic_code=sic_code)
    sic_description = sic_info[0].get("sic_description", "") if sic_info else ""

    rows = []

    for c in companies:
        rows.append({
            "company_name": c.get("CompanyName"),
            "CompanyNumber": c.get("CompanyNumber"),
            "Status": c.get("CompanyStatus"),
            "IncorporationDate": c.get("IncorporationDate"),
            "PostTown": c.get("RegAddress.PostTown"),
            "Postcode": c.get("RegAddress.PostCode"),
            "SICCode": sic_code,
            "SICDescription": sic_description,
        })

    df = pd.DataFrame(rows)

    export_dir = "data/exports"
    os.makedirs(export_dir, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    base_file = f"{export_dir}/sic_{sic_code}_{timestamp}.csv"
    enriched_file = f"{export_dir}/sic_{sic_code}_{timestamp}_enriched.csv"

    # ✅ Save base file
    df.to_csv(base_file, index=False)

    # ✅ ONLY run enrichment if requested AND not already started
    if enrich:
        import threading

        # ✅ Prevent duplicate runs (e.g. double-click / refresh)
        if not os.path.exists(enriched_file):
            threading.Thread(
                target=enrich_companies,
                args=(base_file, enriched_file),
                daemon=True
            ).start()
   

    # ✅ return base file immediately
    return send_file(base_file, as_attachment=True)


@app.route("/download_enriched/<sic_code>")
def download_enriched(sic_code):

    MAX_ROWS = 50  # ✅ limit applied here

    export_dir = "data/exports"

    # Find latest enriched file
    files = [
        f for f in os.listdir(export_dir)
        if f.startswith(f"sic_{sic_code}") and "enriched" in f
    ]

    if not files:
        return "❌ No enriched file found yet."

    latest_file = sorted(files)[-1]
    file_path = os.path.join(export_dir, latest_file)

    # ✅ Read file into DataFrame
    df = pd.read_csv(file_path)

    # ✅ Apply limit HERE
    df = df.head(MAX_ROWS)

    # ✅ Stream back as CSV
    output = StringIO()
    df.to_csv(output, index=False)
    output.seek(0)

    return Response(
        output,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename={latest_file}"
        },
    )


@app.route("/sic_graph/<sic_code>")
def sic_graph(sic_code):

    sic_info = search_sic(sic_code=sic_code)
    sic_description = sic_info[0].get("sic_description", "") if sic_info else ""

    # ✅ 1. Get slicer selections
    selected_region = request.args.get("region")
    selected_town = request.args.get("town")
    selected_nature = request.args.get("nature")
    selected_psc_type = request.args.get("psc_type")
    selected_status = request.args.get("status")

    # ✅ 2. Load company data
    companies = get_companies_by_sic_code(sic_code)
    df = pd.DataFrame(companies)

    # ✅ 3. Clean postcode
    df["postcode"] = (
        df.get("RegAddress.PostCode", "")
        .astype(str)
        .str.strip()
        .str.upper()
    )

    # ✅ 4. Merge ONS postcode lookup
    df = df.merge(
        ONS_DF,
        left_on="postcode",
        right_on="PCDS",
        how="left"
    )

    # ✅ 5. Merge Region lookup
    df = df.merge(
        regions,
        on="RGN25CD",
        how="left"
    )

    # ✅ 6. Remove rows without coordinates
    df = df.dropna(subset=["LAT", "LONG"])

    # ✅ 7. Create slicer-ready fields
    df["region"] = df["Region"]
    df["town"] = df["RegAddress.PostTown"]


    # ✅ 8. Apply filters
    if selected_region:
        df = df[df["region"] == selected_region]

    if selected_town:
        df = df[df["town"] == selected_town]

    if selected_nature and "psc_natures_of_control" in df.columns:
        df = df[
            df["psc_natures_of_control"]
            .fillna("")
            .str.contains(selected_nature, case=False, regex=False)
        ]
    
    if selected_psc_type and "psc_types" in df.columns:
        df = df[
            df["psc_types"]
            .fillna("")
            .str.contains(selected_psc_type, case=False, regex=False)
        ]

    # ✅ Build Company Status chart counts BEFORE applying status filter
    # This means the chart still shows all statuses available after region/town/nature/PSC filters
    if "CompanyStatus" in df.columns:
        status_counts = (
            df["CompanyStatus"]
            .fillna("Unknown")
            .value_counts()
            .to_dict()
        )
    else:
        status_counts = {}

    status_labels = list(status_counts.keys())
    status_values = list(status_counts.values())

    print("Status counts before status filter:", status_counts)

    # ✅ Apply Company Status filter
    if selected_status and "CompanyStatus" in df.columns:
        df = df[
            df["CompanyStatus"]
            .fillna("")
            .eq(selected_status)
        ]

    print("Rows after status filter:", len(df))


    # ✅ ✅ 9. SMART ZOOM + CENTER LOGIC

    # Default (UK-wide)
    zoom_level = 5

    if not df.empty:
        center = {
            "lat": df["LAT"].mean(),
            "lon": df["LONG"].mean()
        }
    else:
        # fallback (rough UK center)
        center = {"lat": 54.5, "lon": -3.0}

    # ✅ Adjust zoom level
    if selected_town and not df.empty:
        zoom_level = 12   # Town-level detail ✅

    elif selected_region and not df.empty:
        zoom_level = 7    # medium zoom

    # ✅ 10. Create map
    fig = px.scatter_map(
        df,
        lat="LAT",
        lon="LONG",
        hover_name="CompanyName",
        hover_data=["postcode", "town", "region"],
        custom_data=["CompanyName", "LAT", "LONG"],
        zoom=zoom_level,
        center=center,
        height=600,
        title=f"SIC {sic_code}: {sic_description}"
    )

    fig.update_layout(
        map_style="open-street-map",
        autosize=True
    )

    graph_html = fig.to_html(
        full_html=False,
        config={"responsive": True}
    )


    # ✅ 11. Build slicer lists from FULL dataset (UNFILTERED)
    full_df = pd.DataFrame(companies)

    # Recreate fields needed for slicers
    full_df["postcode"] = (
        full_df.get("RegAddress.PostCode", "")
        .astype(str)
        .str.strip()
        .str.upper()
    )

    full_df = full_df.merge(
        ONS_DF,
        left_on="postcode",
        right_on="PCDS",
        how="left"
    )

    full_df = full_df.merge(
        regions,
        on="RGN25CD",
        how="left"
    )

    full_df["region"] = full_df["Region"]
    full_df["town"] = full_df["RegAddress.PostTown"]

    # ✅ Edge-case safety (remove blanks)
    full_df = full_df.dropna(subset=["region", "town"])

    # ✅ Count companies per town
    town_counts = full_df["town"].value_counts().to_dict()

    # ✅ Region list
    region_list = sorted(full_df["region"].dropna().unique())

    # ✅ Cascading towns (still respect selected region)
    if selected_region:
        towns = sorted(
            full_df[full_df["region"] == selected_region]["town"]
            .dropna()
            .unique()
        )
    else:
        towns = sorted(full_df["town"].dropna().unique())


    # ✅ 12. Clean PSC names for LinkedIn search before converting to grid records
    if "psc_names" in df.columns:
        df["psc_names_clean"] = df["psc_names"].fillna("").apply(
            lambda x: "; ".join(
                clean_psc_name(name)
                for name in str(x).split("; ")
                if name.strip()
            )
        )
    else:
        df["psc_names_clean"] = ""

    # ✅ 12a. Clean company names for LinkedIn search
    if "CompanyName" in df.columns:
        df["company_name_clean"] = df["CompanyName"].fillna("").apply(
            clean_company_name
        )
    else:
        df["company_name_clean"] = ""

    # ✅ 13. Convert filtered data for grid
    grid_data = df.to_dict(orient="records")

    # ----------------------------------
    # Nature Of Control Chart Data
    # ----------------------------------

    from collections import Counter

    nature_counts = Counter()

    for company in grid_data:

        if company.get("psc_natures_of_control"):

            controls = str(
                company["psc_natures_of_control"]
            ).split("; ")

            for control in controls:

                if control.strip():
                    nature_counts[control.strip()] += 1

    nature_labels = list(nature_counts.keys())
    nature_values = list(nature_counts.values())

    # ----------------------------------
    # PSC Types Chart Data
    # ----------------------------------

    from collections import Counter

    psc_type_counts = Counter()

    for company in grid_data:

        if company.get("psc_types"):

            controls = str(
                company["psc_types"]
            ).split("; ")

            for control in controls:

                if control.strip():
                    psc_type_counts[control.strip()] += 1

    psc_type_labels = list(psc_type_counts.keys())
    psc_type_values = list(psc_type_counts.values())

    print(
        f"SIC={sic_code}, "
        f"Companies={len(df)}, "
        f"Nature Categories={len(nature_labels)}"
    )

    print(
        f"Region={selected_region}, "
        f"Town={selected_town}, "
        f"Nature={selected_nature}, "
        f"PSC Type={selected_psc_type}, "
        f"Status={selected_status}"
    )

    # ✅ Build Clear Nature Filter URL
    clear_nature_params = {}

    if selected_region:
        clear_nature_params["region"] = selected_region

    if selected_town:
        clear_nature_params["town"] = selected_town

    clear_nature_url = url_for(
        "sic_graph",
        sic_code=sic_code,
        **clear_nature_params
    )
    

    return render_template(
        "sic_graph.html",
        sic_code=sic_code,
        sic_description=sic_description,
        graph=graph_html,
        regions=region_list,
        towns=towns,
        selected_region=selected_region,
        selected_town=selected_town,
        selected_nature=selected_nature,
        clear_nature_url=clear_nature_url,
        town_counts=town_counts,
        companies=grid_data,
        nature_labels=nature_labels,
        nature_values=nature_values,
        psc_type_labels=psc_type_labels,
        psc_type_values=psc_type_values,
        selected_psc_type=selected_psc_type,
        status_labels=status_labels,
        status_values=status_values,
        selected_status=selected_status
    )

@app.route("/export_csv")
def export_csv():

    print("EXPORT ROUTE CALLED")
    
    # -------------------------------
    # 1. Get filter values from URL
    # -------------------------------
    sic_code = request.args.get("sic_code")
    selected_region = request.args.get("region")
    selected_town = request.args.get("town")
    selected_nature = request.args.get("nature")
    selected_psc_type = request.args.get("psc_type")
    
    if not sic_code:
        return "Missing SIC code", 400

    # -------------------------------
    # 2. Get SIC description
    # -------------------------------
    sic_info = search_sic(sic_code=sic_code)
    sic_description = sic_info[0].get("sic_description", "") if sic_info else ""

    # -------------------------------
    # 3. Load company data
    # -------------------------------
    companies = get_companies_by_sic_code(sic_code)
    df = pd.DataFrame(companies)

    if df.empty:
        return "No companies found for this SIC code", 404

    # -------------------------------
    # 4. Clean postcode
    # -------------------------------
    df["postcode"] = (
        df.get("RegAddress.PostCode", "")
        .astype(str)
        .str.strip()
        .str.upper()
    )

    # -------------------------------
    # 5. Merge ONS postcode lookup
    # -------------------------------
    df = df.merge(
        ONS_DF,
        left_on="postcode",
        right_on="PCDS",
        how="left"
    )

    # -------------------------------
    # 6. Merge Region lookup
    # -------------------------------
    df = df.merge(
        regions,
        on="RGN25CD",
        how="left"
    )

    # -------------------------------
    # 7. Create filter fields
    # -------------------------------
    df["region"] = df["Region"]
    df["town"] = df["RegAddress.PostTown"]

    # -------------------------------
    # 8. Apply same filters as sic_graph
    # -------------------------------
    if selected_region:
        df = df[df["region"] == selected_region]

    if selected_town:
        df = df[df["town"] == selected_town]

    if selected_nature and "psc_natures_of_control" in df.columns:
        df = df[
            df["psc_natures_of_control"]
            .fillna("")
            .str.contains(selected_nature, case=False, regex=False)
        ]

    if selected_psc_type and "psc_types" in df.columns:
        df = df[
            df["psc_types"]
            .fillna("")
            .str.contains(selected_psc_type, case=False, regex=False)
        ]

    if selected_status and "CompanyStatus" in df.columns:
        df = df[
            df["CompanyStatus"]
            .fillna("")
            .eq(selected_status)
        ]

    # -------------------------------
    # 9. Choose export columns
    # -------------------------------
    export_columns = {
        "CompanyName": "Company Name",
        "CompanyNumber": "Company Number",
        "CompanyStatus": "Company Status",
        "IncorporationDate": "Incorporation Date",
        "RegAddress.PostTown": "Town",
        "region": "Region",
        "postcode": "Postcode",
        "active_psc_count": "Active PSC Count",
        "psc_names": "PSC Names",
        "psc_types": "PSC Types",
        "psc_natures_of_control": "Nature Of Control"
    }

    available_columns = [
        col for col in export_columns.keys()
        if col in df.columns
    ]

    export_df = df[available_columns].rename(
        columns=export_columns
    )

    # Add SIC details
    export_df.insert(0, "SIC Code", sic_code)
    export_df.insert(1, "SIC Description", sic_description)

    # -------------------------------
    # 10. Create CSV in memory
    # -------------------------------
    output = StringIO()
    export_df.to_csv(output, index=False)
    output.seek(0)

    # -------------------------------
    # 11. Build clean filename
    # -------------------------------
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    filename_parts = [f"sic_{sic_code}"]

    if selected_region:
        filename_parts.append(selected_region.replace(" ", "_"))

    if selected_town:
        filename_parts.append(selected_town.replace(" ", "_"))

    filename_parts.append(timestamp)

    filename = "_".join(filename_parts) + ".csv"

    # -------------------------------
    # 12. Return file download
    # -------------------------------
    return Response(
        output,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename={filename}"
        }
    )

@app.route("/about")
def about():
    return render_template("about.html")


if __name__ == "__main__":
    if os.environ.get("FLASK_ENV") == "development":
        app.run(debug=True, use_reloader=False)
    else:
        serve(app, host="0.0.0.0", port=5000)
