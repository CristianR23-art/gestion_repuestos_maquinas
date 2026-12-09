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

# --- CONFIGURACIÓN DE PÁGINA Y ESTILOS CÁLIDOS CON CELESTE ---
st.set_page_config(
    page_title="Gestión de Repuestos por Máquina",
    page_icon="⚙️",
    layout="wide"
)

st.markdown("""
    <style>
    /* Fondo principal cálido marfil y textos oscuros legibles */
    .stApp, [data-testid="stAppViewContainer"], [data-testid="stHeader"] {
        background-color: #FAF8F5 !important;
        color: #1E293B !important;
    }
    [data-testid="stSidebar"] {
        background-color: #E0F2FE !important;
        border-right: 1px solid #BAE6FD;
    }
    h1, h2, h3, h4, p, label, span, .stMarkdown {
        color: #1E293B !important;
    }
    /* Tarjetas, formularios y métricas */
    div[data-testid="stExpander"], div[data-testid="stForm"], div[data-testid="stMetric"] {
        background-color: #FFFFFF !important;
        border: 1px solid #BAE6FD !important;
        border-radius: 10px;
        padding: 12px;
    }
    /* Inputs, selectores y buscadores en claro con borde celeste */
    div[data-baseweb="select"] > div,
    div[data-baseweb="input"] > div,
    textarea {
        background-color: #FFFFFF !important;
        color: #0F172A !important;
        border: 1px solid #7DD3FC !important;
        border-radius: 8px !important;
    }
    /* Cargador de archivos */
    section[data-testid="stFileUploaderDropzone"] {
        background-color: #F0F9FF !important;
        border: 1px dashed #0284C7 !important;
        color: #0F172A !important;
    }
    /* Botones principales en celeste */
    .stButton > button, button[kind="primaryFormSubmit"] {
        background-color: #0284C7 !important;
        color: #FFFFFF !important;
        border: none !important;
        border-radius: 8px !important;
    }
    .stButton > button:hover, button[kind="primaryFormSubmit"]:hover {
        background-color: #0369A1 !important;
    }
    .stButton > button p, button[kind="primaryFormSubmit"] p {
        color: #FFFFFF !important;
    }
    /* Pestaña activa */
    button[data-baseweb="tab"][aria-selected="true"] {
        border-bottom-color: #0284C7 !important;
        color: #0284C7 !important;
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

tab_buscar, tab_nuevo, tab_estadisticas = st.tabs([
    "🔍 Buscar Repuestos",
    "➕ Cargar Nuevo Repuesto / Falla",
    "📊 Estadísticas y Uso"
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
# PESTAÑA 2: CARGAR NUEVO REPUESTO / MOVIMIENTO
# ==============================================================================
with tab_nuevo:
    st.subheader("Registrar repuesto nuevo o movimiento")
    with st.form("form_repuesto", clear_on_submit=True):
        c1, c2, c3 = st.columns(3)
        maq_destino = c1.selectbox("Máquina o Área destino:", list(maquinas.keys()))
        nro_doc = c2.text_input("Nro. de documento:")
        fecha_cont = c3.date_input(
            "Fecha de contabilización:",
            value=date.today(),
            format="DD/MM/YYYY"
        )

        c4, c5, c6 = st.columns([1, 2, 1])
        nro_art = c4.text_input("Nro. de artículo *:")
        desc_art = c5.text_input("Descripción del artículo *:")
        cant_art = c6.number_input("Cantidad:", min_value=0.0, step=1.0, value=1.0)

        sinonimos_art = st.text_input("Sinónimos de descripción (separados por coma):")
        problema_art = st.text_area("Problema / Motivo del cambio:")
        foto_subida = st.file_uploader("Subir foto real del repuesto (opcional):", type=["jpg", "jpeg", "png"])

        enviado = st.form_submit_button("Guardar en Google Sheets")

        if enviado:
            if not nro_art or not desc_art:
                st.error("El número de artículo y la descripción son obligatorios.")
            else:
                link_final = ""
                if foto_subida and CARPETA_DRIVE_ID:
                    with st.spinner("Creando carpeta y subiendo foto a Drive..."):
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
                    sinonimos=sinonimos_art,
                    cantidad=cant_art,
                    problema=problema_art,
                    link_referencia=link_final
                )

                ss = gc.open(NOMBRE_SHEET)
                ws = ss.worksheet(maq_destino)
                ws.append_row(nuevo_obj.to_sheet_row())
                st.cache_data.clear()
                st.success(f"Repuesto '{nro_art}' guardado en '{maq_destino}' correctamente.")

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
                st.bar_chart(top_cantidad, color="#0284C7")

            with col_graf2:
                st.markdown("##### 🔄 Top 10: Mayor Frecuencia de Pedido")
                top_frecuencia = (
                    resumen_insumos.sort_values("Frecuencia_Pedidos", ascending=False)
                    .head(10)
                    .set_index("Artículo")[["Frecuencia_Pedidos"]]
                )
                st.bar_chart(top_frecuencia, color="#38BDF8")
        else:
            st.warning("No se encontraron movimientos de repuestos en el rango de fechas seleccionado.")
    else:
        st.info("Aún no hay movimientos registrados para generar las gráficas.")
