import streamlit as st
import gspread
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
from google import genai
from google.genai import types
from dataclasses import dataclass, field
from typing import List
from urllib.parse import quote_plus
from datetime import date
from rapidfuzz import fuzz
from PIL import Image
import json

# --- CONFIGURACIÓN DE PÁGINA ---
st.set_page_config(page_title="Gestión de Repuestos por Máquina", layout="wide")

ENCABEZADOS_HOJA = [
    "nro de documento",
    "fecha de contabilizacion",
    "nro de articulo",
    "descripcion del articulo",
    "sinonimos",
    "cantidad",
    "problema",
    "link de imagen de referencia"
]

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

    def __post_init__(self):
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
            texto = f"{r.nro_articulo} {r.descripcion_articulo} {r.sinonimos} {r.problema} {r.link_referencia}".lower()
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

def obtener_cliente_ia():
    api_key = st.secrets.get("gemini_api_key", "")
    if not api_key:
        return None
    return genai.Client(api_key=api_key)

def subir_foto_a_drive(drive_service, archivo_subido, nombre_maquina: str, nro_articulo: str, folder_raiz_id: str) -> str:
    query = f"name='{nombre_maquina}' and '{folder_raiz_id}' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false"
    res = drive_service.files().list(q=query, fields="files(id)").execute().get("files", [])
    if res:
        maquina_folder_id = res[0]["id"]
    else:
        meta = {"name": nombre_maquina, "mimeType": "application/vnd.google-apps.folder", "parents": [folder_raiz_id]}
        maquina_folder_id = drive_service.files().create(body=meta, fields="id").execute()["id"]

    archivo_subido.seek(0)
    nombre_archivo = f"{nro_articulo}_{archivo_subido.name}"
    file_metadata = {"name": nombre_archivo, "parents": [maquina_folder_id]}
    media = MediaIoBaseUpload(archivo_subido, mimetype=archivo_subido.type, resumable=True)
    archivo_creado = drive_service.files().create(body=file_metadata, media_body=media, fields="id, webViewLink").execute()
    return archivo_creado.get("webViewLink", "")

@st.cache_data(ttl=300)
def cargar_datos(_gc, nombre_sheet: str) -> dict:
    ss = _gc.open(nombre_sheet)
    objetos_maquinas = {}
    hojas = ss.worksheets()
    if not hojas:
        return objetos_maquinas

    rangos = [f"'{ws.title}'" for ws in hojas]
    respuesta_lote = ss.values_batch_get(rangos)
    value_ranges = respuesta_lote.get("valueRanges", [])

    for ws, vr in zip(hojas, value_ranges):
        filas = vr.get("values", [])
        lista_rep = []
        for f in filas[1:]:
            if len(f) >= 4 and any(f):
                try:
                    cant = float(str(f[5]).replace(",", ".")) if len(f) > 5 and str(f[5]).strip() else 0.0
                except ValueError:
                    cant = 0.0
                lista_rep.append(MovimientoRepuesto(
                    area_maquina=ws.title,
                    nro_documento=f[0] if len(f) > 0 else "",
                    fecha_contabilizacion=f[1] if len(f) > 1 else "",
                    nro_articulo=f[2] if len(f) > 2 else "",
                    descripcion_articulo=f[3] if len(f) > 3 else "",
                    sinonimos=f[4] if len(f) > 4 else "",
                    cantidad=cant,
                    problema=f[6] if len(f) > 6 else "",
                    link_referencia=f[7] if len(f) > 7 else ""
                ))
        objetos_maquinas[ws.title] = AreaOMaquina(nombre=ws.title, repuestos=lista_rep)
    return objetos_maquinas

def crear_hoja_maquina(gc, nombre_sheet: str, nueva_maquina: str):
    ss = gc.open(nombre_sheet)
    ws = ss.add_worksheet(title=nueva_maquina.strip(), rows=200, cols=10)
    ws.append_row(ENCABEZADOS_HOJA)
    st.cache_data.clear()

def analizar_busqueda_con_ia(cliente_ia, consulta_texto: str, imagen_pil, lista_repuestos: List[MovimientoRepuesto]):
    catalogo_resumido = [
        {
            "idx": i,
            "maquina": r.area_maquina,
            "codigo": r.nro_articulo,
            "descripcion": r.descripcion_articulo,
            "sinonimos": r.sinonimos,
            "problema": r.problema
        }
        for i, r in enumerate(lista_repuestos)
    ]

    prompt = f"""
    Eres un asistente experto en mantenimiento industrial y gestión de repuestos.
    Analiza la consulta del usuario y/o la imagen adjunta del repuesto físico.
    1. Identifica técnicamente qué pieza o repuesto es (nombre técnico, sinónimos industriales, posibles códigos visibles).
    2. Revisa el siguiente inventario de repuestos y devuelve los índices (`idx`) de los registros que coincidan o sean equivalentes/similares.

    Consulta del usuario: "{consulta_texto}"
    Inventario disponible (JSON):
    {json.dumps(catalogo_resumido[:400], ensure_ascii=False)}

    Responde ÚNICAMENTE con un JSON válido con esta estructura:
    {{
        "diagnostico_pieza": "Breve descripción técnica de lo que buscas o se ve en la foto y palabras clave sugeridas",
        "indices_coincidentes": [0, 5, 12]
    }}
    """

    contenido = [prompt]
    if imagen_pil is not None:
        contenido.append(imagen_pil)

    import time
    modelos_respaldo = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-2.5-flash-lite"]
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
                time.sleep(1)
                continue
            raise e

    if respuesta is None:
        raise ultimo_error

    return json.loads(respuesta.text)

    return json.loads(respuesta.text)

# --- INTERFAZ PRINCIPAL ---
st.title("Visualizador y Gestión de Repuestos por Máquina")

NOMBRE_SHEET = "MAQUINAS"
CARPETA_DRIVE_ID = st.secrets.get("drive_folder_id", "")

gc, drive_service = conectar_google()
maquinas = cargar_datos(gc, NOMBRE_SHEET)
cliente_ia = obtener_cliente_ia()

# 1. FLUJO SUPERIOR DEL DIAGRAMA: ¿EXISTE LA MÁQUINA EN LA LISTA DE MÁQUINAS?
st.subheader("1. Selección o Registro de Máquina / Área")
col_sel, col_crear = st.columns([2, 1])

with col_sel:
    opciones_maquinas = ["TODAS LAS MÁQUINAS"] + list(maquinas.keys()) + ["➕ NO EXISTE LA MÁQUINA (Crear hoja nueva)"]
    seleccion_maq = st.selectbox("¿Existe la máquina en la lista?", opciones_maquinas)

if seleccion_maq == "➕ NO EXISTE LA MÁQUINA (Crear hoja nueva)":
    with st.container(border=True):
        st.markdown("### Crear nueva hoja de máquina en Excel (`MAQUINAS`)")
        nuevo_nombre_maq = st.text_input("Nombre de la nueva máquina o área (ej. INYECTORA 7, EXTRUSORA 2):")
        if st.button("Crear Hoja en Google Sheets", type="primary"):
            if not nuevo_nombre_maq.strip():
                st.error("Ingresa un nombre válido para la máquina.")
            elif nuevo_nombre_maq.strip() in maquinas:
                st.warning("Esa máquina ya existe en el libro.")
            else:
                with st.spinner("Creando pestaña y encabezados en Google Sheets..."):
                    crear_hoja_maquina(gc, NOMBRE_SHEET, nuevo_nombre_maq)
                st.success(f"Hoja '{nuevo_nombre_maq.strip()}' creada correctamente.")
                st.rerun()
    st.stop()

# Definición del universo de búsqueda según máquina elegida
if seleccion_maq == "TODAS LAS MÁQUINAS":
    repuestos_base = [r for m in maquinas.values() for r in m.repuestos]
else:
    repuestos_base = maquinas[seleccion_maq].repuestos

st.divider()

# 2. FLUJO DE REVISIÓN, BÚSQUEDA POR SIMILITUD / IA Y CARGA DE NUEVO REPUESTO
tab_buscar, tab_nuevo = st.tabs(["🔍 Revisar y Buscar Repuestos (Similitud / IA)", "➕ Cargar Repuesto Nuevo"])

with tab_buscar:
    c_busq1, c_busq2 = st.columns([2, 1])
    with c_busq1:
        texto_busqueda = st.text_input(
            "Buscar por Nro. de artículo, descripción, sinónimos, problema o link:",
            placeholder="Ej. rodamiento 6205, fuga de aceite, contactor 24V..."
        )
    with c_busq2:
        foto_busqueda = st.file_uploader(
            "Buscar por foto del repuesto (IA):",
            type=["jpg", "jpeg", "png"],
            key="foto_busq"
        )

    usar_ia = st.toggle(
        "Activar Asistente de IA para mejorar búsqueda (semántica y por foto)",
        value=bool(foto_busqueda),
        disabled=(cliente_ia is None)
    )
    if cliente_ia is None:
        st.caption("ℹ️ Para activar el Asistente de IA y búsqueda por foto, agrega `gemini_api_key` en Secrets de Streamlit.")

    resultados_finales = []

    if usar_ia and cliente_ia and (texto_busqueda.strip() or foto_busqueda is not None):
        with st.spinner("Asistente de IA analizando repuesto y buscando coincidencias..."):
            img_pil = Image.open(foto_busqueda) if foto_busqueda else None
            if img_pil:
                st.image(img_pil, caption="Foto analizada", width=180)
            try:
                analisis = analizar_busqueda_con_ia(cliente_ia, texto_busqueda, img_pil, repuestos_base)
                st.info(f"**Asistente IA:** {analisis.get('diagnostico_pieza', '')}")
                indices = analisis.get("indices_coincidentes", [])
                resultados_finales = [repuestos_base[i] for i in indices if 0 <= i < len(repuestos_base)]
            except Exception as e:
                st.warning(f"No se pudo completar el análisis con IA ({e}). Mostrando búsqueda por similitud estándar.")
                resultados_finales = AreaOMaquina("Temp", repuestos_base).buscar(texto_busqueda)
    else:
        resultados_finales = AreaOMaquina("Temp", repuestos_base).buscar(texto_busqueda)

    st.write(f"**{len(resultados_finales)}** repuestos encontrados en **{seleccion_maq}**")

    if resultados_finales:
        datos_tabla = [
            {
                "Máquina/Área": r.area_maquina,
                "Nro. Documento": r.nro_documento,
                "Fecha Contab.": r.fecha_contabilizacion,
                "Nro. Artículo": r.nro_articulo,
                "Descripción": r.descripcion_articulo,
                "Sinónimos": r.sinonimos,
                "Cantidad": r.cantidad,
                "Problema": r.problema,
                "Link Ref.": r.link_referencia
            }
            for r in resultados_finales
        ]
        st.dataframe(
            datos_tabla,
            use_container_width=True,
            column_config={"Link Ref.": st.column_config.LinkColumn("Ver Imagen / Ref.")}
        )
    else:
        # FLUJO DEL DIAGRAMA: ¿No hay repuesto? -> Cargar los datos para repuesto nuevo
        st.warning("No se encontró el repuesto en la hoja seleccionada.")
        st.info("👉 Cambia a la pestaña **'➕ Cargar Repuesto Nuevo'** arriba para registrar este repuesto en la máquina.")

with tab_nuevo:
    st.subheader("Cargar datos para repuesto nuevo")
    lista_hojas = list(maquinas.keys())
    idx_defecto = lista_hojas.index(seleccion_maq) if seleccion_maq in lista_hojas else 0

    with st.form("form_repuesto", clear_on_submit=True):
        c1, c2, c3 = st.columns(3)
        maq_destino = c1.selectbox("Máquina a la que pertenece *:", lista_hojas, index=idx_defecto)
        nro_doc = c2.text_input("Número de documento:")
        fecha_cont = c3.date_input("Fecha de contabilización:", value=date.today())

        c4, c5, c6 = st.columns([1, 2, 1])
        nro_art = c4.text_input("Nro. de artículo *:")
        desc_art = c5.text_input("Descripción del artículo *:")
        cant_art = c6.number_input("Cantidad:", min_value=0.0, step=1.0, value=1.0)

        sinonimos_art = st.text_input("Sinónimos de descripción (separados por coma):")
        problema_art = st.text_area("Problema / Motivo del cambio:")
        link_manual = st.text_input("Link de imagen de referencia (opcional, se genera automático si se deja vacío):")
        foto_subida = st.file_uploader("O subir foto real del repuesto a Google Drive:", type=["jpg", "jpeg", "png"])

        enviado = st.form_submit_button("Guardar repuesto en la hoja", type="primary")

        if enviado:
            if not nro_art.strip() or not desc_art.strip():
                st.error("El Nro. de artículo y la Descripción del artículo son obligatorios.")
            else:
                link_final = link_manual.strip()
                if foto_subida and CARPETA_DRIVE_ID:
                    with st.spinner("Subiendo foto a Google Drive..."):
                        link_final = subir_foto_a_drive(drive_service, foto_subida, maq_destino, nro_art, CARPETA_DRIVE_ID)

                nuevo_obj = MovimientoRepuesto(
                    area_maquina=maq_destino,
                    nro_documento=nro_doc.strip(),
                    fecha_contabilizacion=fecha_cont.strftime("%d/%m/%Y"),
                    nro_articulo=nro_art.strip(),
                    descripcion_articulo=desc_art.strip(),
                    sinonimos=sinonimos_art.strip(),
                    cantidad=cant_art,
                    problema=problema_art.strip(),
                    link_referencia=link_final
                )

                ss = gc.open(NOMBRE_SHEET)
                ws = ss.worksheet(maq_destino)
                ws.append_row(nuevo_obj.to_sheet_row())
                st.cache_data.clear()
                st.success(f"Repuesto '{nro_art}' guardado en '{maq_destino}'.")
                st.rerun()
