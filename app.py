import json
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import List, Optional
from urllib.parse import quote_plus

import gspread
import pandas as pd
import streamlit as st
from google import genai
from google.genai import types
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
from PIL import Image
from rapidfuzz import fuzz

# --- CONFIGURACIÓN DE PÁGINA Y ESTILOS ARENA CÁLIDO + CELESTE ---
st.set_page_config(
    page_title="Gestión de Repuestos por Máquina",
    page_icon="⚙️",
    layout="wide"
)

st.markdown("""
    <style>
    /* Fondo arena cálido descansado para la vista */
    .stApp, [data-testid="stAppViewContainer"], [data-testid="stHeader"] {
        background-color: #EAE4D7 !important;
        color: #1E293B !important;
    }
    [data-testid="stSidebar"] {
        background-color: #D0E7F5 !important;
        border-right: 1px solid #93C5FD;
    }
    h1, h2, h3, h4, p, label, span, .stMarkdown {
        color: #1E293B !important;
    }
    /* Tarjetas, formularios y métricas en crema suave */
    div[data-testid="stExpander"], div[data-testid="stForm"], div[data-testid="stMetric"] {
        background-color: #F5F1E8 !important;
        border: 1px solid #7DD3FC !important;
        border-radius: 10px;
        padding: 12px;
    }
    /* Inputs, selectores y buscadores */
    div[data-baseweb="select"] > div,
    div[data-baseweb="input"] > div,
    textarea {
        background-color: #F8FAFC !important;
        color: #0F172A !important;
        border: 1px solid #38BDF8 !important;
        border-radius: 8px !important;
    }
    /* Cargador de archivos */
    section[data-testid="stFileUploaderDropzone"] {
        background-color: #E0F2FE !important;
        border: 1px dashed #0369A1 !important;
        color: #0F172A !important;
    }
    /* Botones principales en celeste */
    .stButton > button, button[kind="primaryFormSubmit"] {
        background-color: #0369A1 !important;
        color: #FFFFFF !important;
        border: none !important;
        border-radius: 8px !important;
    }
    .stButton > button:hover, button[kind="primaryFormSubmit"]:hover {
        background-color: #075985 !important;
    }
    .stButton > button p, button[kind="primaryFormSubmit"] p {
        color: #FFFFFF !important;
    }
    /* Pestaña activa */
    button[data-baseweb="tab"][aria-selected="true"] {
        border-bottom-color: #0369A1 !important;
        color: #0369A1 !important;
    }
    </style>
""", unsafe_allow_html=True)

# --- FUNCIONES AUXILIARES DE FECHA (DD/MM/YYYY) ---
def parsear_fecha_ddmmyyyy(texto_fecha: str) -> Optional[date]:
    """Convierte fechas en formato D/M/YYYY o DD/MM/YYYY (ej. 20/1/2020 o 26/11/2026) a date."""
    if not texto_fecha:
        return None
    limpio = str(texto_fecha).strip().replace("-", "/")
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(limpio, fmt).date()
        except ValueError:
            continue
    return None

# --- MODELO POO ---
@dataclass
class MovimientoRepuesto:
    area_maquina: str
    nro_documento: str
    fecha_contabilizacion: str
    nro_articulo: str
    descripcion_articulo: str
    sinonimos: str = ""
    cantidad: float = 0.0
    problema: str = ""
    link_referencia: str = ""
    fecha_obj: Optional[date] = field(default=None, repr=False)

    def __post_init__(self):
        if self.fecha_obj is None:
            self.fecha_obj = parsear_fecha_ddmmyyyy(self.fecha_contabilizacion)
        if not self.link_referencia and self.descripcion_articulo:
            query = quote_plus(f"{self.nro_articulo} {self.descripcion_articulo}".strip())
            self.link_referencia = f"https://www.google.com/search?tbm=isch&q={query}"

    def to_sheet_row(self) -> list:
        return [
            self.nro_documento,
            self.fecha_contabilizacion,
            self.nro_articulo,
            self.descripcion_articulo,
            self.sinonimos,
            self.cantidad,
            self.problema,
            self.link_referencia
        ]

@dataclass
class AreaOMaquina:
    nombre: str
    repuestos: List[MovimientoRepuesto] = field(default_factory=list)

    def buscar(self, consulta: str, umbral: int = 65) -> List[MovimientoRepuesto]:
        if not consulta.strip():
            return self.repuestos
        resultados = []
        q = consulta.lower().strip()
        for r in self.repuestos:
            texto = f"{r.nro_articulo} {r.descripcion_articulo} {r.sinonimos} {r.problema}".lower()
            if q in texto or fuzz.partial_ratio(q, texto) >= umbral:
                resultados.append(r)
        return resultados

# --- CONEXIÓN A GOOGLE SHEETS, DRIVE Y GEMINI ---
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive"
]

@st.cache_resource
def conectar_google():
    creds_dict = dict(st.secrets["gcp_service_account"])
    creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    gc = gspread.authorize(creds)
    drive_service = build("drive", "v3", credentials=creds)
    return gc, drive_service

def subir_foto_a_drive(drive_service, archivo_subido, nombre_maquina: str, nro_articulo: str, folder_raiz_id: str) -> str:
    query = (
        f"name='{nombre_maquina}' and '{folder_raiz_id}' in parents "
        "and mimeType='application/vnd.google-apps.folder' and trashed=false"
    )
    res = drive_service.files().list(q=query, fields="files(id)").execute().get("files", [])
    if res:
        maquina_folder_id = res[0]["id"]
    else:
        meta = {
            "name": nombre_maquina,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [folder_raiz_id]
        }
        maquina_folder_id = drive_service.files().create(body=meta, fields="id").execute()["id"]

    nombre_archivo = f"{nro_articulo}_{archivo_subido.name}"
    file_metadata = {"name": nombre_archivo, "parents": [maquina_folder_id]}
    media = MediaIoBaseUpload(archivo_subido, mimetype=archivo_subido.type, resumable=True)
    archivo_creado = drive_service.files().create(
        body=file_metadata,
        media_body=media,
        fields="id, webViewLink"
    ).execute()
    return archivo_creado.get("webViewLink", "")

@st.cache_data(ttl=300)
def leer_hojas_crudas(_gc, nombre_sheet: str) -> dict:
    ss = _gc.open(nombre_sheet)
    hojas = ss.worksheets()
    if not hojas:
        return {}
    rangos = [f"'{ws.title}'" for ws in hojas]
    respuesta_lote = ss.values_batch_get(rangos)
    value_ranges = respuesta_lote.get("valueRanges", [])
    return {ws.title: vr.get("values", []) for ws, vr in zip(hojas, value_ranges)}

def cargar_datos(_gc, nombre_sheet: str) -> dict:
    datos_crudos = leer_hojas_crudas(_gc, nombre_sheet)
    objetos_maquinas = {}
    for titulo, filas in datos_crudos.items():
        lista_rep = []
        for f in filas[1:]:
            if len(f) >= 4 and any(f):
                try:
                    cant = float(str(f[5]).replace(",", ".")) if len(f) > 5 and str(f[5]).strip() else 0.0
                except ValueError:
                    cant = 0.0
                lista_rep.append(MovimientoRepuesto(
                    area_maquina=titulo,
                    nro_documento=f[0] if len(f) > 0 else "",
                    fecha_contabilizacion=f[1] if len(f) > 1 else "",
                    nro_articulo=f[2] if len(f) > 2 else "",
                    descripcion_articulo=f[3] if len(f) > 3 else "",
                    sinonimos=f[4] if len(f) > 4 else "",
                    cantidad=cant,
                    problema=f[6] if len(f) > 6 else "",
                    link_referencia=f[7] if len(f) > 7 else ""
                ))
        objetos_maquinas[titulo] = AreaOMaquina(nombre=titulo, repuestos=lista_rep)
    return objetos_maquinas

def analizar_busqueda_con_ia(consulta_texto: str, imagen_pil, catalogo_resumen: list) -> dict:
    api_key = st.secrets.get("gemini_api_key", "")
    if not api_key:
        raise ValueError("Falta configurar 'gemini_api_key' en Streamlit Secrets.")

    cliente_ia = genai.Client(api_key=api_key)

    prompt = f"""
    Eres un asistente técnico experto en mantenimiento industrial y repuestos de maquinaria.
    Analiza la consulta del técnico y/o la imagen adjunta, y compárala con este catálogo de repuestos disponibles:
    {json.dumps(catalogo_resumen[:250], ensure_ascii=False)}

    Consulta del usuario: "{consulta_texto}"

    Responde ÚNICAMENTE en formato JSON válido con esta estructura exacta:
    {{
        "diagnostico": "Breve explicación técnica de qué pieza es o qué falla describe el usuario",
        "palabras_clave": ["palabra1", "palabra2", "palabra3"],
        "articulos_coincidentes": ["codigo_articulo_1", "codigo_articulo_2"]
    }}
    """

    contenido = [prompt]
    if imagen_pil is not None:
        contenido.append(imagen_pil)

    modelos_respaldo = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.0-flash"]
    respuesta = None
    ultimo_error = None

    for modelo in modelos_respaldo:
        try:
            respuesta = cliente_ia.models.generate_content(
                model=modelo,
                contents=contenido,
                config=types.GenerateContentConfig(response_mime_type="application/json")
            )
            break
        except Exception as e:
            ultimo_error = e
            if "503" in str(e) or "429" in str(e):
                time.sleep(1.5)
                continue
            raise e

    if respuesta is None:
        raise ultimo_error

    return json.loads(respuesta.text)

def generar_sinonimos_con_ia(nro_articulo: str, descripcion: str, problema: str = "", imagen_pil=None) -> str:
    api_key = st.secrets.get("gemini_api_key", "")
    if not api_key:
        raise ValueError("Falta configurar 'gemini_api_key' en Streamlit Secrets.")

    cliente_ia = genai.Client(api_key=api_key)

    prompt = f"""
    Eres un experto en mantenimiento industrial y catálogos de repuestos de maquinaria.
    Genera entre 5 y 8 sinónimos técnicos, nombres alternativos usados en planta o términos equivalentes en español para el siguiente repuesto.
    
    Código de artículo: "{nro_articulo}"
    Descripción principal: "{descripcion}"
    Contexto / Falla donde se usa: "{problema}"

    Reglas:
    - Responde ÚNICAMENTE con una lista separada por comas, en una sola línea, sin viñetas ni explicaciones.
    - Incluye variantes habituales en taller (ej. si es "rodamiento rígido de bolas", incluir "ruleman, balero, cojinete, rodamiento").
    - Si se adjunta una imagen, aprovecha detalles visibles (material, tipo de rosca, forma, conexión) para enriquecer los sinónimos.
    """

    contenido = [prompt]
    if imagen_pil is not None:
        contenido.append(imagen_pil)

    modelos_respaldo = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.0-flash"]
    respuesta = None
    ultimo_error = None

    for modelo in modelos_respaldo:
        try:
            respuesta = cliente_ia.models.generate_content(
                model=modelo,
                contents=contenido
            )
            break
        except Exception as e:
            ultimo_error = e
            if "503" in str(e) or "429" in str(e):
                time.sleep(1.5)
                continue
            raise e

    if respuesta is None:
        raise ultimo_error

    return respuesta.text.strip().rstrip(".")

def procesar_lote_pedidos_con_ia(df_crudo: pd.DataFrame, lista_pestanas: list) -> pd.DataFrame:
    """
    Agrupa por Nro. de Documento, interpreta rangos como pp(1-4), sp(5), tp(6),
    asigna la pestaña de máquina exacta, extrae el problema individual de cada posición,
    genera sinónimos con Gemini y crea los links de imágenes de referencia.
    """
    api_key = st.secrets.get("gemini_api_key", "")
    cliente_ia = genai.Client(api_key=api_key) if api_key else None

    # 1. Mapeo flexible de columnas habituales en Excel/CSV
    mapa_cols = {}
    for col in df_crudo.columns:
        c_low = str(col).lower().strip()
        if any(k in c_low for k in ["doc", "pedido", "orden", "vale"]):
            mapa_cols["nro_documento"] = col
        elif any(k in c_low for k in ["fecha", "contab", "date"]):
            mapa_cols["fecha"] = col
        elif any(k in c_low for k in ["pos", "linea", "renglon"]):
            mapa_cols["posicion"] = col
        elif any(k in c_low for k in ["art", "cod", "material", "sku", "item"]):
            mapa_cols["nro_articulo"] = col
        elif any(k in c_low for k in ["desc", "texto", "nombre", "repuesto"]):
            mapa_cols["descripcion"] = col
        elif any(k in c_low for k in ["cant", "qty", "unid"]):
            mapa_cols["cantidad"] = col
        elif any(k in c_low for k in ["prob", "falla", "motivo", "obs", "nota", "comentario"]):
            mapa_cols["problema"] = col
        elif any(k in c_low for k in ["sinon", "alias"]):
            mapa_cols["sinonimos"] = col

    registros_base = []
    contador_por_doc = {}

    for _, row in df_crudo.iterrows():
        desc = str(row.get(mapa_cols.get("descripcion", ""), "")).strip()
        art = str(row.get(mapa_cols.get("nro_articulo", ""), "")).strip()
        if (not desc or desc == "nan") and (not art or art == "nan"):
            continue
        desc = "" if desc == "nan" else desc
        art = "" if art == "nan" else art

        doc = str(row.get(mapa_cols.get("nro_documento", ""), "")).strip()
        doc = "" if doc == "nan" else doc

        # Calcular número de posición dentro del documento (1, 2, 3...)
        if "posicion" in mapa_cols and str(row.get(mapa_cols["posicion"], "")).strip() not in ("", "nan"):
            try:
                pos_item = int(float(str(row[mapa_cols["posicion"]]).strip()))
            except ValueError:
                contador_por_doc[doc] = contador_por_doc.get(doc, 0) + 1
                pos_item = contador_por_doc[doc]
        else:
            contador_por_doc[doc] = contador_por_doc.get(doc, 0) + 1
            pos_item = contador_por_doc[doc]

        # Normalizar fecha a DD/MM/YYYY
        f_raw = str(row.get(mapa_cols.get("fecha", ""), "")).strip()
        f_parsed = parsear_fecha_ddmmyyyy(f_raw)
        if f_parsed is None:
            try:
                f_parsed = pd.to_datetime(f_raw, dayfirst=True).date()
            except Exception:
                f_parsed = date.today()
        fecha_str = f_parsed.strftime("%d/%m/%Y")

        # Normalizar cantidad
        try:
            cant = float(str(row.get(mapa_cols.get("cantidad", ""), 1.0)).replace(",", "."))
        except ValueError:
            cant = 1.0

        prob_raw = str(row.get(mapa_cols.get("problema", ""), "")).strip()
        prob_raw = "" if prob_raw == "nan" else prob_raw

        sin_raw = str(row.get(mapa_cols.get("sinonimos", ""), "")).strip()
        sin_raw = "" if sin_raw == "nan" else sin_raw

        query_img = quote_plus(f"{art} {desc}".strip())
        link_img = f"https://www.google.com/search?tbm=isch&q={query_img}"

        registros_base.append({
            "Pos.": pos_item,
            "Pestaña Destino": "pedidos generales" if "pedidos generales" in lista_pestanas else lista_pestanas[0],
            "Nro. Documento": doc,
            "Fecha": fecha_str,
            "Nro. Artículo": art,
            "Descripción": desc,
            "Sinónimos": sin_raw,
            "Cantidad": cant,
            "Problema / Referencia": prob_raw,
            "Link Imagen": link_img
        })

    df_resultado = pd.DataFrame(registros_base)
    if df_resultado.empty or cliente_ia is None:
        return df_resultado

    # Propagar nota/observación si en el Excel solo venía escrita en la primera fila del documento
    for doc_id, grupo in df_resultado.groupby("Nro. Documento", sort=False):
        if doc_id:
            notas_no_vacias = [n for n in grupo["Problema / Referencia"] if n.strip()]
            if notas_no_vacias:
                nota_completa = notas_no_vacias[0]
                for idx in grupo.index:
                    if not df_resultado.at[idx, "Problema / Referencia"].strip():
                        df_resultado.at[idx, "Problema / Referencia"] = nota_completa

    # 2. Procesar en bloques de hasta 20 ítems para interpretar pp(1-4), sp(5), tp(6), etc.
    modelos_respaldo = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.0-flash"]
    indices_todos = list(df_resultado.index)
    tamano_lote = 20

    for inicio in range(0, len(indices_todos), tamano_lote):
        lote_idx = indices_todos[inicio:inicio + tamano_lote]
        items_prompt = []
        for idx in lote_idx:
            r = df_resultado.loc[idx]
            items_prompt.append({
                "id": int(idx),
                "nro_documento": r["Nro. Documento"],
                "posicion_en_pedido": int(r["Pos."]),
                "articulo": r["Nro. Artículo"],
                "descripcion": r["Descripción"],
                "texto_pedido_completo": r["Problema / Referencia"]
            })

        prompt = f"""
        Eres un planificador de mantenimiento industrial experto en interpretar pedidos de repuestos.
        Tienes esta lista EXACTA de pestañas de máquinas/áreas disponibles en Google Sheets:
        {json.dumps(lista_pestanas, ensure_ascii=False)}

        Observa cómo el usuario redacta el campo "texto_pedido_completo":
        - Usa prefijos como "pp(1):", "sp(2):", "tp(6):", o rangos como "pp(1-4):" que indican a qué posición o rango de posiciones ("posicion_en_pedido") dentro de ese "nro_documento" corresponde cada máquina o motivo.
        - Ejemplo 1: "pp(1):Para cambio correctivo de termocuplas averiadas uniloy 2, zeta. sp(2):Uso para limpieza de repuestos, solicitar la pistola de aire con pulverizador. planta titese" -> La posición 1 va a la pestaña de Uniloy 2 (o Zeta) con problema "Para cambio correctivo de termocuplas averiadas", y la posición 2 va a la pestaña de Planta Titese (o pedidos generales si no existe) con problema "Uso para limpieza de repuestos, solicitar la pistola de aire con pulverizador".
        - Ejemplo 2: "pp(1-4): conexion de bomba sistema PCI planta 5.1. sp(5): Reposicion de acople vulcan para bombas de vacio en planta 3. tp(6): Reposición de stock para reserva ante eventual fall. husky 4, planta 3" -> Las posiciones 1, 2, 3 y 4 van a la pestaña correspondiente a sistema PCI / planta 5.1; la posición 5 va a bombas de vacio / planta 3; la posición 6 va a husky 4.

        Para cada ítem de la lista:
        1. "pestana": Elige el nombre EXACTO de la lista de pestañas que corresponda a esa posición según el texto (si menciona una máquina como "uniloy 2", "husky 4", "Pavan 1", busca su pestaña equivalente; si es general de planta o no hay pestaña específica para esa máquina, usa "pedidos generales" si existe en la lista).
        2. "problema_limpio": Extrae ÚNICAMENTE el motivo/problema específico correspondiente a esa posición (sin arrastrar el texto de las otras posiciones del pedido).
        3. "sinonimos": Genera entre 4 y 7 sinónimos técnicos o nombres alternativos usados en taller separados por comas.

        Ítems a analizar:
        {json.dumps(items_prompt, ensure_ascii=False)}

        Responde ÚNICAMENTE con un JSON válido (lista de objetos):
        [
            {{
                "id": 0,
                "pestana": "nombre_exacto_de_pestana",
                "problema_limpio": "motivo específico solo de esta posición",
                "sinonimos": "sinonimo1, sinonimo2, sinonimo3"
            }}
        ]
        """

        for modelo in modelos_respaldo:
            try:
                resp = cliente_ia.models.generate_content(
                    model=modelo,
                    contents=[prompt],
                    config=types.GenerateContentConfig(response_mime_type="application/json")
                )
                sugerencias = json.loads(resp.text)
                for sug in sugerencias:
                    idx = sug.get("id")
                    if idx in df_resultado.index:
                        pest = sug.get("pestana", "")
                        if pest in lista_pestanas:
                            df_resultado.at[idx, "Pestaña Destino"] = pest
                        prob_limpio = str(sug.get("problema_limpio", "")).strip()
                        if prob_limpio:
                            df_resultado.at[idx, "Problema / Referencia"] = prob_limpio
                        if not df_resultado.at[idx, "Sinónimos"]:
                            df_resultado.at[idx, "Sinónimos"] = sug.get("sinonimos", "")
                break
            except Exception as e:
                if "503" in str(e) or "429" in str(e):
                    time.sleep(1.5)
                    continue
                break

    return df_resultado

# --- INICIALIZACIÓN ---
st.title("⚙️ Visualizador y Gestión de Repuestos por Máquina")

NOMBRE_SHEET = "MAQUINAS"
CARPETA_DRIVE_ID = st.secrets.get("drive_folder_id", "")

gc, drive_service = conectar_google()
maquinas = cargar_datos(gc, NOMBRE_SHEET)

# Calcular fechas mínima y máxima globales de toda la base de datos
todas_las_fechas = [
    r.fecha_obj
    for m in maquinas.values()
    for r in m.repuestos
    if r.fecha_obj is not None
]
fecha_min_global = min(todas_las_fechas) if todas_las_fechas else date.today()
fecha_max_global = max(todas_las_fechas) if todas_las_fechas else date.today()

with st.sidebar:
    st.header("Control de Datos")
    if st.button("🔄 Sincronizar con Google Sheets", use_container_width=True):
        st.cache_data.clear()
        st.rerun()
    st.caption("Los datos se actualizan automáticamente cada 5 minutos o al presionar este botón.")

tab_buscar, tab_nuevo, tab_estadisticas, tab_importar = st.tabs([
    "🔍 Buscar Repuestos",
    "➕ Cargar Nuevo Repuesto / Falla",
    "📊 Estadísticas y Uso",
    "📥 Importar y Reorganizar Pedidos"
])

# ==============================================================================
# PESTAÑA 1: BUSCADOR CON FILTRO DE FECHAS (DD/MM/YYYY) + IA
# ==============================================================================
with tab_buscar:
    col1, col2 = st.columns([1, 2])
    with col1:
        opciones = ["TODAS LAS MÁQUINAS"] + list(maquinas.keys())
        seleccion = st.selectbox("Seleccionar Máquina / Área:", opciones)
    with col2:
        texto_busqueda = st.text_input(
            "Buscar por código, descripción, sinónimo o síntoma de falla:",
            placeholder="Ej: rodamiento 6205, fuga de aire en cilindro, sensor inductivo..."
        )

    # Fila de filtro por rango de fechas (DD/MM/YYYY)
    col_fecha1, col_fecha2 = st.columns([1, 2])
    with col_fecha1:
        filtrar_fecha_busqueda = st.checkbox("📅 Filtrar búsqueda por fechas", value=False)
    with col_fecha2:
        rango_busqueda = st.date_input(
            "Rango de fechas (Desde - Hasta):",
            value=(fecha_min_global, fecha_max_global),
            min_value=fecha_min_global,
            max_value=fecha_max_global,
            format="DD/MM/YYYY",
            disabled=not filtrar_fecha_busqueda,
            key="fecha_busqueda_principal"
        )

    # Fila de Asistente IA
    col_ia1, col_ia2 = st.columns([1, 2])
    with col_ia1:
        usar_ia = st.toggle("🤖 Activar Asistente de IA", value=False)
    with col_ia2:
        foto_busqueda = st.file_uploader(
            "Buscar por foto del repuesto (IA):",
            type=["jpg", "jpeg", "png"],
            disabled=not usar_ia
        )

    # 1. Universo base por máquina
    universo_repuestos = []
    if seleccion == "TODAS LAS MÁQUINAS":
        for m in maquinas.values():
            universo_repuestos.extend(m.repuestos)
    else:
        universo_repuestos = maquinas[seleccion].repuestos

    # 2. Aplicar filtro de fechas al universo antes de buscar
    if filtrar_fecha_busqueda and isinstance(rango_busqueda, tuple) and len(rango_busqueda) == 2:
        f_inicio, f_fin = rango_busqueda
        universo_repuestos = [
            r for r in universo_repuestos
            if r.fecha_obj is not None and (f_inicio <= r.fecha_obj <= f_fin)
        ]

    # 3. Buscar por IA o por similitud estándar sobre el universo ya filtrado
    resultados_totales = []

    if usar_ia and (texto_busqueda.strip() or foto_busqueda is not None):
        img_pil = None
        if foto_busqueda is not None:
            img_pil = Image.open(foto_busqueda)
            img_pil.thumbnail((1024, 1024))
            st.image(img_pil, caption="Imagen cargada para análisis", width=180)

        catalogo_ia = [
            {
                "codigo": r.nro_articulo,
                "descripcion": r.descripcion_articulo,
                "sinonimos": r.sinonimos,
                "maquina": r.area_maquina
            }
            for r in universo_repuestos
        ]

        try:
            with st.spinner("Analizando repuesto con IA..."):
                analisis = analizar_busqueda_con_ia(texto_busqueda, img_pil, catalogo_ia)

            st.info(f"**Diagnóstico IA:** {analisis.get('diagnostico', '')}")
            codigos_ia = {str(c).strip().lower() for c in analisis.get("articulos_coincidentes", [])}
            palabras_ia = [str(p).strip().lower() for p in analisis.get("palabras_clave", [])]

            vistos = set()
            for r in universo_repuestos:
                id_fila = (r.area_maquina, r.nro_documento, r.nro_articulo, r.fecha_contabilizacion)
                if r.nro_articulo.strip().lower() in codigos_ia and id_fila not in vistos:
                    resultados_totales.append(r)
                    vistos.add(id_fila)

            if not resultados_totales and palabras_ia:
                for kw in palabras_ia:
                    for r in universo_repuestos:
                        id_fila = (r.area_maquina, r.nro_documento, r.nro_articulo, r.fecha_contabilizacion)
                        texto_r = f"{r.nro_articulo} {r.descripcion_articulo} {r.sinonimos} {r.problema}".lower()
                        if (kw in texto_r or fuzz.partial_ratio(kw, texto_r) >= 70) and id_fila not in vistos:
                            resultados_totales.append(r)
                            vistos.add(id_fila)

        except Exception as e:
            st.warning(f"No se pudo completar el análisis con IA ({e}). Mostrando búsqueda por similitud estándar.")
            maq_temp = AreaOMaquina(nombre="Filtro", repuestos=universo_repuestos)
            resultados_totales = maq_temp.buscar(texto_busqueda)
    else:
        maq_temp = AreaOMaquina(nombre="Filtro", repuestos=universo_repuestos)
        resultados_totales = maq_temp.buscar(texto_busqueda)

    st.write(f"**{len(resultados_totales)}** registros encontrados")
    if resultados_totales:
        datos_tabla = [
            {
                "Máquina/Área": r.area_maquina,
                "Doc.": r.nro_documento,
                "Fecha": r.fecha_contabilizacion,
                "Artículo": r.nro_articulo,
                "Descripción": r.descripcion_articulo,
                "Sinónimos": r.sinonimos,
                "Cant.": r.cantidad,
                "Problema": r.problema,
                "Referencia": r.link_referencia
            }
            for r in resultados_totales
        ]
        st.dataframe(
            datos_tabla,
            use_container_width=True,
            column_config={"Referencia": st.column_config.LinkColumn("Ver Imagen / Ref.")}
        )

# ==============================================================================
# PESTAÑA 2: CARGAR NUEVO REPUESTO / MOVIMIENTO (CON GENERADOR DE SINÓNIMOS IA)
# ==============================================================================
with tab_nuevo:
    st.subheader("Registrar repuesto nuevo o movimiento")

    if "sinonimos_sugeridos" not in st.session_state:
        st.session_state["sinonimos_sugeridos"] = ""

    c1, c2, c3 = st.columns(3)
    maq_destino = c1.selectbox("Máquina o Área destino:", list(maquinas.keys()), key="nuevo_maq")
    nro_doc = c2.text_input("Nro. de documento:", key="nuevo_doc")
    fecha_cont = c3.date_input(
        "Fecha de contabilización:",
        value=date.today(),
        format="DD/MM/YYYY",
        key="nuevo_fecha"
    )

    c4, c5, c6 = st.columns([1, 2, 1])
    nro_art = c4.text_input("Nro. de artículo *:", key="nuevo_art")
    desc_art = c5.text_input("Descripción del artículo *:", key="nuevo_desc")
    cant_art = c6.number_input("Cantidad:", min_value=0.0, step=1.0, value=1.0, key="nuevo_cant")

    problema_art = st.text_area("Problema / Motivo del cambio:", key="nuevo_prob")
    foto_subida = st.file_uploader(
        "Subir foto real del repuesto (opcional):",
        type=["jpg", "jpeg", "png"],
        key="nuevo_foto"
    )

    col_sin1, col_sin2 = st.columns([3, 1])
    with col_sin2:
        st.write("")
        st.write("")
        if st.button("✨ Generar sinónimos IA", use_container_width=True):
            if not desc_art.strip() and foto_subida is None:
                st.warning("Escribe la descripción del artículo o sube una foto primero.")
            else:
                try:
                    img_temp = None
                    if foto_subida is not None:
                        img_temp = Image.open(foto_subida)
                        img_temp.thumbnail((1024, 1024))
                    with st.spinner("Generando sinónimos técnicos..."):
                        sugeridos = generar_sinonimos_con_ia(nro_art, desc_art, problema_art, img_temp)
                        st.session_state["sinonimos_sugeridos"] = sugeridos
                except Exception as e:
                    st.error(f"No se pudieron generar los sinónimos con IA: {e}")

    with col_sin1:
        sinonimos_art = st.text_input(
            "Sinónimos de descripción (separados por coma — se autocompletan con IA si lo dejas vacío):",
            value=st.session_state["sinonimos_sugeridos"],
            key="input_sinonimos"
        )

    if st.button("💾 Guardar en Google Sheets", type="primary"):
        if not nro_art.strip() or not desc_art.strip():
            st.error("El número de artículo y la descripción son obligatorios.")
        else:
            sinonimos_final = sinonimos_art.strip()

            if not sinonimos_final:
                try:
                    img_temp = None
                    if foto_subida is not None:
                        img_temp = Image.open(foto_subida)
                        img_temp.thumbnail((1024, 1024))
                    with st.spinner("Generando sinónimos automáticamente antes de guardar..."):
                        sinonimos_final = generar_sinonimos_con_ia(nro_art, desc_art, problema_art, img_temp)
                except Exception as e:
                    st.warning(f"No se pudieron generar sinónimos automáticos ({e}). Se guardará sin sinónimos.")

            link_final = ""
            if foto_subida and CARPETA_DRIVE_ID:
                with st.spinner("Creando carpeta y subiendo foto a Drive..."):
                    foto_subida.seek(0)
                    link_final = subir_foto_a_drive(
                        drive_service,
                        foto_subida,
                        maq_destino,
                        nro_art,
                        CARPETA_DRIVE_ID
                    )

            nuevo_obj = MovimientoRepuesto(
                area_maquina=maq_destino,
                nro_documento=nro_doc,
                fecha_contabilizacion=fecha_cont.strftime("%d/%m/%Y"),
                nro_articulo=nro_art,
                descripcion_articulo=desc_art,
                sinonimos=sinonimos_final,
                cantidad=cant_art,
                problema=problema_art,
                link_referencia=link_final
            )

            ss = gc.open(NOMBRE_SHEET)
            ws = ss.worksheet(maq_destino)
            ws.append_row(nuevo_obj.to_sheet_row())
            st.session_state["sinonimos_sugeridos"] = ""
            st.cache_data.clear()
            st.success(f"Repuesto '{nro_art}' guardado en '{maq_destino}' con sinónimos: {sinonimos_final}")

# ==============================================================================
# PESTAÑA 3: ESTADÍSTICAS DE USO Y FRECUENCIA CON FILTRO DE FECHAS (DD/MM/YYYY)
# ==============================================================================
with tab_estadisticas:
    st.subheader("📊 Análisis de Uso y Frecuencia de Insumos")

    todos_los_movimientos = []
    for nombre_maq, obj_maq in maquinas.items():
        for rep in obj_maq.repuestos:
            todos_los_movimientos.append({
                "Máquina": nombre_maq,
                "Fecha": rep.fecha_obj,
                "Artículo": f"{rep.nro_articulo} - {rep.descripcion_articulo}",
                "Cantidad": rep.cantidad
            })

    if todos_los_movimientos:
        df_uso = pd.DataFrame(todos_los_movimientos)

        col_f1, col_f2, col_f3 = st.columns([1.2, 1.3, 1.5])
        with col_f1:
            activar_filtro_fecha = st.checkbox("Filtrar gráficas por fechas", value=False)

        with col_f2:
            rango_fechas = st.date_input(
                "Seleccione Desde - Hasta:",
                value=(fecha_min_global, fecha_max_global),
                min_value=fecha_min_global,
                max_value=fecha_max_global,
                format="DD/MM/YYYY",
                disabled=not activar_filtro_fecha,
                key="fecha_estadisticas"
            )

        with col_f3:
            lista_maquinas = ["Todas las máquinas"] + sorted(df_uso["Máquina"].unique().tolist())
            maq_seleccionada = st.selectbox("Filtrar estadísticas por máquina:", lista_maquinas)

        df_filtrado = df_uso.copy()

        if maq_seleccionada != "Todas las máquinas":
            df_filtrado = df_filtrado[df_filtrado["Máquina"] == maq_seleccionada]

        if activar_filtro_fecha and isinstance(rango_fechas, tuple) and len(rango_fechas) == 2:
            inicio, fin = rango_fechas
            df_filtrado = df_filtrado[
                df_filtrado["Fecha"].notna() &
                (df_filtrado["Fecha"] >= inicio) &
                (df_filtrado["Fecha"] <= fin)
            ]

        if not df_filtrado.empty:
            m1, m2, m3 = st.columns(3)
            m1.metric("Total de pedidos / registros", len(df_filtrado))
            m2.metric("Unidades totales consumidas", f"{df_filtrado['Cantidad'].sum():,.1f}")
            m3.metric("Artículos distintos", df_filtrado["Artículo"].nunique())

            st.divider()

            resumen_insumos = (
                df_filtrado.groupby("Artículo", as_index=False)
                .agg(
                    Cantidad_Total=("Cantidad", "sum"),
                    Frecuencia_Pedidos=("Artículo", "count")
                )
            )

            col_graf1, col_graf2 = st.columns(2)

            with col_graf1:
                st.markdown("##### 📦 Top 10: Mayor Cantidad Consumida")
                top_cantidad = (
                    resumen_insumos.sort_values("Cantidad_Total", ascending=False)
                    .head(10)
                    .set_index("Artículo")[["Cantidad_Total"]]
                )
                st.bar_chart(top_cantidad, color="#0369A1")

            with col_graf2:
                st.markdown("##### 🔄 Top 10: Mayor Frecuencia de Pedido")
                top_frecuencia = (
                    resumen_insumos.sort_values("Frecuencia_Pedidos", ascending=False)
                    .head(10)
                    .set_index("Artículo")[["Frecuencia_Pedidos"]]
                )
                st.bar_chart(top_frecuencia, color="#0EA5E9")
        else:
            st.warning("No se encontraron movimientos de repuestos en el rango de fechas seleccionado.")
    else:
        st.info("Aún no hay movimientos registrados para generar las gráficas.")

# ==============================================================================
# PESTAÑA 4: IMPORTAR ARCHIVO DE PEDIDOS Y REORGANIZAR POR MÁQUINA
# ==============================================================================
with tab_importar:
    st.subheader("📥 Importación Masiva y Clasificación Automática por Máquina")
    st.markdown(
        "Sube un archivo **Excel (.xlsx, .xls)** o **CSV** con nuevos pedidos. "
        "El sistema interpreta tus notas por posición (ej. `pp(1-4): ...`, `sp(5): ...`, `tp(6): ...`), "
        "separa el motivo de cada ítem, genera los **sinónimos**, crea los **links de imágenes** "
        "y los clasifica en las pestañas correspondientes de tu Google Sheet."
    )

    archivo_lote = st.file_uploader(
        "Seleccionar archivo de pedidos:",
        type=["xlsx", "xls", "csv"],
        key="uploader_lote_pedidos"
    )

    if archivo_lote is not None:
        try:
            if archivo_lote.name.endswith(".csv"):
                df_subido = pd.read_csv(archivo_lote)
            else:
                df_subido = pd.read_excel(archivo_lote)

            st.write(f"**Vista previa del archivo cargado ({len(df_subido)} filas):**")
            st.dataframe(df_subido.head(5), use_container_width=True)

            if st.button("🤖 Procesar, Generar Sinónimos/Links y Clasificar", type="primary"):
                with st.spinner("Analizando posiciones, generando sinónimos y asignando máquinas..."):
                    df_procesado = procesar_lote_pedidos_con_ia(df_subido, list(maquinas.keys()))
                    st.session_state["df_lote_listo"] = df_procesado

        except Exception as e:
            st.error(f"Error al leer el archivo: {e}")

    if "df_lote_listo" in st.session_state and not st.session_state["df_lote_listo"].empty:
        st.divider()
        st.markdown("### ✅ Revisa y ajusta la clasificación antes de guardar")
        st.caption("Puedes hacer doble clic en cualquier celda (por ejemplo, cambiar la 'Pestaña Destino') antes de confirmar.")

        df_editado = st.data_editor(
            st.session_state["df_lote_listo"],
            use_container_width=True,
            num_rows="dynamic",
            column_config={
                "Pestaña Destino": st.column_config.SelectboxColumn(
                    "Pestaña Destino (Máquina)",
                    options=list(maquinas.keys()),
                    required=True
                ),
                "Link Imagen": st.column_config.LinkColumn("Link Referencia")
            },
            key="editor_lote_final"
        )

        if st.button("💾 Distribuir y Guardar Todo en Google Sheets", type="primary"):
            with st.spinner("Distribuyendo filas entre las pestañas de Google Sheets..."):
                ss = gc.open(NOMBRE_SHEET)
                agrupado = df_editado.groupby("Pestaña Destino")
                total_guardados = 0

                for nombre_pestana, grupo in agrupado:
                    ws = ss.worksheet(nombre_pestana)
                    filas_a_insertar = []
                    for _, r in grupo.iterrows():
                        mov = MovimientoRepuesto(
                            area_maquina=nombre_pestana,
                            nro_documento=str(r["Nro. Documento"]),
                            fecha_contabilizacion=str(r["Fecha"]),
                            nro_articulo=str(r["Nro. Artículo"]),
                            descripcion_articulo=str(r["Descripción"]),
                            sinonimos=str(r["Sinónimos"]),
                            cantidad=float(r["Cantidad"]),
                            problema=str(r["Problema / Referencia"]),
                            link_referencia=str(r["Link Imagen"])
                        )
                        filas_a_insertar.append(mov.to_sheet_row())

                    if filas_a_insertar:
                        ws.append_rows(filas_a_insertar, value_input_option="USER_ENTERED")
                        total_guardados += len(filas_a_insertar)

                del st.session_state["df_lote_listo"]
                st.cache_data.clear()
                st.success(f"¡Listo! Se distribuyeron y guardaron **{total_guardados} pedidos** en sus respectivas pestañas.")
