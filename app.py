import streamlit as st
import gspread
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
from dataclasses import dataclass, field
from typing import List
from urllib.parse import quote_plus
from datetime import date
from rapidfuzz import fuzz

# --- CONFIGURACIÓN DE PÁGINA ---
st.set_page_config(page_title="Gestión de Repuestos por Máquina", layout="wide")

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
            texto = f"{r.nro_articulo} {r.descripcion_articulo} {r.sinonimos} {r.problema}".lower()
            if q in texto or fuzz.partial_ratio(q, texto) >= umbral:
                resultados.append(r)
        return resultados

# --- CONEXIÓN A GOOGLE SHEETS Y DRIVE ---
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive"
]

@st.cache_resource
def conectar_google():
    # Lee las credenciales guardadas en Streamlit Secrets
    creds_dict = dict(st.secrets["gcp_service_account"])
    creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    gc = gspread.authorize(creds)
    drive_service = build("drive", "v3", credentials=creds)
    return gc, drive_service

def subir_foto_a_drive(drive_service, archivo_subido, nombre_maquina: str, nro_articulo: str, folder_raiz_id: str) -> str:
    """Crea carpeta por máquina si no existe y sube la foto del repuesto."""
    # 1. Buscar o crear carpeta de la máquina
    query = f"name='{nombre_maquina}' and '{folder_raiz_id}' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false"
    res = drive_service.files().list(q=query, fields="files(id)").execute().get("files", [])
    if res:
        maquina_folder_id = res[0]["id"]
    else:
        meta = {"name": nombre_maquina, "mimeType": "application/vnd.google-apps.folder", "parents": [folder_raiz_id]}
        maquina_folder_id = drive_service.files().create(body=meta, fields="id").execute()["id"]

    # 2. Subir archivo con el código de artículo en el nombre
    nombre_archivo = f"{nro_articulo}_{archivo_subido.name}"
    file_metadata = {"name": nombre_archivo, "parents": [maquina_folder_id]}
    media = MediaIoBaseUpload(archivo_subido, mimetype=archivo_subido.type, resumable=True)
    archivo_creado = drive_service.files().create(body=file_metadata, media_body=media, fields="id, webViewLink").execute()
    return archivo_creado.get("webViewLink", "")

@st.cache_data(ttl=300)
def cargar_datos(_gc, nombre_sheet: str) -> dict:
    ss = _gc.open(nombre_sheet)
    objetos_maquinas = {}
    
    # Obtiene los nombres de todas las pestañas en 1 lectura de metadatos
    hojas = ss.worksheets()
    if not hojas:
        return objetos_maquinas
        
    # Descarga TODAS las pestañas en una única llamada por lotes (1 sola lectura de cuota)
    rangos = [f"'{ws.title}'" for ws in hojas]
    respuesta_lote = ss.values_batch_get(rangos)
    value_ranges = respuesta_lote.get("valueRanges", [])
    
    for ws, vr in zip(hojas, value_ranges):
        filas = vr.get("values", [])
        lista_rep = []
        for f in filas[1:]:  # Salta encabezados
            if len(f) >= 4 and any(f):
                lista_rep.append(MovimientoRepuesto(
                    area_maquina=ws.title,
                    nro_documento=f[0] if len(f) > 0 else "",
                    fecha_contabilizacion=f[1] if len(f) > 1 else "",
                    nro_articulo=f[2] if len(f) > 2 else "",
                    descripcion_articulo=f[3] if len(f) > 3 else "",
                    sinonimos=f[4] if len(f) > 4 else "",
                    cantidad=float(f[5]) if len(f) > 5 and str(f[5]).replace('.', '', 1).isdigit() else 0.0,
                    problema=f[6] if len(f) > 6 else "",
                    link_referencia=f[7] if len(f) > 7 else ""
                ))
        objetos_maquinas[ws.title] = AreaOMaquina(nombre=ws.title, repuestos=lista_rep)
    return objetos_maquinas

# --- INTERFAZ VISUAL ---
st.title("Visualizador y Gestión de Repuestos por Máquina")

NOMBRE_SHEET = "MAQUINAS"  # Nombre de tu Google Sheet
CARPETA_DRIVE_ID = st.secrets.get("drive_folder_id", "")

gc, drive_service = conectar_google()
maquinas = cargar_datos(gc, NOMBRE_SHEET)

tab_buscar, tab_nuevo = st.tabs(["Buscar Repuestos", "Cargar Nuevo Repuesto / Falla"])

with tab_buscar:
    col1, col2 = st.columns([1, 2])
    with col1:
        opciones = ["TODAS LAS MÁQUINAS"] + list(maquinas.keys())
        seleccion = st.selectbox("Seleccionar Máquina / Área:", opciones)
    with col2:
        texto_busqueda = st.text_input("Buscar por código, descripción, sinónimo o problema:")

    resultados_totales = []
    if seleccion == "TODAS LAS MÁQUINAS":
        for m in maquinas.values():
            resultados_totales.extend(m.buscar(texto_busqueda))
    else:
        resultados_totales = maquinas[seleccion].buscar(texto_busqueda)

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

with tab_nuevo:
    st.subheader("Registrar repuesto nuevo o movimiento")
    with st.form("form_repuesto", clear_on_submit=True):
        c1, c2, c3 = st.columns(3)
        maq_destino = c1.selectbox("Máquina o Área destino:", list(maquinas.keys()))
        nro_doc = c2.text_input("Nro. de documento:")
        fecha_cont = c3.date_input("Fecha de contabilización:", value=date.today())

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
                        link_final = subir_foto_a_drive(drive_service, foto_subida, maq_destino, nro_art, CARPETA_DRIVE_ID)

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
