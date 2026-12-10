import streamlit as st

st.set_page_config(
    page_title="Gestión de Repuestos por Máquina",
    page_icon="⚙️",
    layout="wide"
)

try:
    import gc as py_gc
    import json
    import re
    import time
    from dataclasses import dataclass, field
    from datetime import date, datetime
    from typing import List, Optional
    from urllib.parse import quote_plus

    import gspread
    import pandas as pd
    from google import genai
    from google.genai import types
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseUpload
    from PIL import Image
    from rapidfuzz import fuzz

    # --- ESTILOS ARENA CÁLIDO + CELESTE ---
    st.markdown("""
        <style>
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
        div[data-testid="stAlert"] p, div[data-testid="stAlert"] span {
            color: inherit !important;
        }
        div[data-testid="stExpander"], div[data-testid="stForm"], div[data-testid="stMetric"] {
            background-color: #F5F1E8 !important;
            border: 1px solid #7DD3FC !important;
            border-radius: 10px;
            padding: 12px;
        }
        div[data-baseweb="select"] > div,
        div[data-baseweb="input"] > div,
        textarea {
            background-color: #F8FAFC !important;
            color: #0F172A !important;
            border: 1px solid #38BDF8 !important;
            border-radius: 8px !important;
        }
        section[data-testid="stFileUploaderDropzone"] {
            background-color: #E0F2FE !important;
            border: 1px dashed #0369A1 !important;
            color: #0F172A !important;
        }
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
        button[data-baseweb="tab"][aria-selected="true"] {
            border-bottom-color: #0369A1 !important;
            color: #0369A1 !important;
        }
        </style>
    """, unsafe_allow_html=True)

    # --- FUNCIONES AUXILIARES DE TEXTO Y FECHA (DD/MM/YYYY) ---
    def _quitar_acentos(texto: str) -> str:
        reemplazos = str.maketrans("áéíóúüñÁÉÍÓÚÜÑ", "aeiouunAEIOUUN")
        return texto.translate(reemplazos)

    def parsear_fecha_ddmmyyyy(texto_fecha: str) -> Optional[date]:
        if not texto_fecha:
            return None
        limpio = str(texto_fecha).strip().replace("-", "/")
        for fmt in ("%d/%m/%Y", "%d/%m/%y"):
            try:
                return datetime.strptime(limpio, fmt).date()
            except ValueError:
                continue
        return None

    # --- MODELO POO LIGERO ---
    @dataclass(slots=True)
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

        def obtener_link(self) -> str:
            if self.link_referencia:
                return self.link_referencia
            if self.descripcion_articulo:
                query = quote_plus(f"{self.nro_articulo} {self.descripcion_articulo}".strip())
                return f"https://www.google.com/search?tbm=isch&q={query}"
            return ""

        def to_sheet_row(self) -> list:
            return [
                self.nro_documento,
                self.fecha_contabilizacion,
                self.nro_articulo,
                self.descripcion_articulo,
                self.sinonimos,
                self.cantidad,
                self.problema,
                self.obtener_link()
            ]

    @dataclass(slots=True)
    class AreaOMaquina:
        nombre: str
        repuestos: List[MovimientoRepuesto] = field(default_factory=list)

        def buscar(self, consulta: str, modo_aproximado: bool = False) -> List[MovimientoRepuesto]:
            q_limpia = _quitar_acentos(consulta).lower().strip()
            if not q_limpia:
                return self.repuestos

            tokens = [t for t in re.split(r"\s+", q_limpia) if t]
            exactos_codigo = []
            coincidencias_todas_palabras = []
            coincidencias_difusas = []

            for r in self.repuestos:
                cod_norm = _quitar_acentos(r.nro_articulo).lower().strip()
                desc_norm = _quitar_acentos(r.descripcion_articulo).lower()
                sin_norm = _quitar_acentos(r.sinonimos).lower()
                prob_norm = _quitar_acentos(r.problema).lower()
                texto_completo = f"{cod_norm} {desc_norm} {sin_norm} {prob_norm}"

                # 1. Prioridad máxima: coincidencia exacta o prefijo de código de artículo
                if cod_norm == q_limpia or (len(q_limpia) >= 4 and cod_norm.startswith(q_limpia)):
                    exactos_codigo.append(r)
                    continue

                # 2. Todas las palabras buscadas deben estar presentes en el registro (AND estricto)
                if all(tok in texto_completo for tok in tokens):
                    # Sub-prioridad si la frase exacta está en descripción o sinónimos
                    if q_limpia in desc_norm or q_limpia in sin_norm:
                        exactos_codigo.append(r)
                    else:
                        coincidencias_todas_palabras.append(r)
                    continue

                # 3. Solo si el usuario activa búsqueda aproximada (para errores de tipeo)
                if modo_aproximado and len(q_limpia) >= 4:
                    score = fuzz.token_set_ratio(q_limpia, f"{desc_norm} {sin_norm}")
                    if score >= 85:
                        coincidencias_difusas.append((score, r))

            coincidencias_difusas.sort(key=lambda x: x[0], reverse=True)
            return exactos_codigo + coincidencias_todas_palabras + [item[1] for item in coincidencias_difusas]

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

    @st.cache_data(ttl=300, show_spinner="Cargando catálogo desde Google Sheets...")
    def cargar_datos(_gc, nombre_sheet: str) -> dict:
        ss = _gc.open(nombre_sheet)
        hojas = ss.worksheets()
        if not hojas:
            return {}
        rangos = [f"'{ws.title}'" for ws in hojas]
        respuesta_lote = ss.values_batch_get(rangos)
        value_ranges = respuesta_lote.get("valueRanges", [])

        objetos_maquinas = {}
        for ws, vr in zip(hojas, value_ranges):
            titulo = ws.title
            filas = vr.get("values", [])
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
        {json.dumps(catalogo_resumen[:200], ensure_ascii=False)}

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

    def _normalizar_token_maquina(texto: str) -> str:
        t = _quitar_acentos(texto).lower().strip()
        t = re.sub(r"[-_/]+", " ", t)
        t = re.sub(r"\s+", " ", t)
        return t

    def _parsear_bloques_posicion(comentario: str) -> list:
        if not comentario:
            return []
        patron = re.finditer(r"\b(?:pp|sp|tp|cp|qp)\s*\(([^)]+)\)\s*:?", comentario, flags=re.IGNORECASE)
        matches = list(patron)
        if not matches:
            return []

        bloques = []
        for idx_m, m in enumerate(matches):
            spec = m.group(1).strip()
            posiciones_incluidas = []
            for parte in spec.split(","):
                parte = parte.strip()
                if "-" in parte:
                    trozos = parte.split("-", 1)
                    if trozos[0].strip().isdigit() and trozos[1].strip().isdigit():
                        inicio_r, fin_r = int(trozos[0].strip()), int(trozos[1].strip())
                        posiciones_incluidas.extend(range(inicio_r, fin_r + 1))
                elif parte.isdigit():
                    posiciones_incluidas.append(int(parte))

            inicio_texto = m.end()
            fin_texto = matches[idx_m + 1].start() if idx_m + 1 < len(matches) else len(comentario)
            segmento = comentario[inicio_texto:fin_texto].strip()
            if posiciones_incluidas and segmento:
                bloques.append((posiciones_incluidas, segmento))
        return bloques

    def _extraer_segmento_posicion(comentario: str, pos: int) -> str:
        bloques = _parsear_bloques_posicion(comentario)
        if not bloques:
            return comentario
        for posiciones, segmento in bloques:
            if pos in posiciones:
                return segmento
        return comentario

    def _reordenar_posiciones_por_contenido(grupo: pd.DataFrame) -> dict:
        notas = [n for n in grupo["Problema / Referencia"] if str(n).strip()]
        if not notas:
            return {}
        bloques = _parsear_bloques_posicion(notas[0])
        if len(bloques) <= 1:
            return {}

        total_pos_bloques = sum(len(b[0]) for b in bloques)
        if total_pos_bloques != len(grupo):
            return {}

        sinonimos_tecnicos = {
            "ventilador": ["ventilador", "cooler", "fan", "extractor"],
            "cooler": ["ventilador", "cooler", "fan"],
            "conector": ["conector", "cable", "ficha", "enchufe", "borne"],
            "cable": ["conector", "cable", "ficha"],
            "reparo": ["polypak", "polipak", "wiper", "sello", "reten", "o-ring", "oring", "junta", "guarnizione", "kit"],
            "sello": ["polypak", "polipak", "wiper", "sello", "reten", "o-ring", "oring", "junta"],
            "cilindro": ["polypak", "polipak", "wiper", "sello", "reten", "embolo", "vastago", "cilindro"],
        }

        asignaciones_bloque = {i: [] for i in range(len(bloques))}
        filas_sin_match = []

        for idx in grupo.index:
            desc_norm = _normalizar_token_maquina(str(grupo.at[idx, "Descripción"]))
            palabras_desc = set(re.findall(r"[a-z0-9]{3,}", desc_norm))

            mejor_b = None
            mejor_puntaje = 0

            for b_idx, (_, seg_texto) in enumerate(bloques):
                seg_norm = _normalizar_token_maquina(seg_texto)
                palabras_seg = set(re.findall(r"[a-z0-9]{3,}", seg_norm))

                puntaje = len(palabras_desc & palabras_seg) * 10
                for p_seg in palabras_seg:
                    for clave, equivalentes in sinonimos_tecnicos.items():
                        if clave in p_seg:
                            if any(eq in desc_norm for eq in equivalentes):
                                puntaje += 15

                if puntaje > mejor_puntaje:
                    mejor_puntaje = puntaje
                    mejor_b = b_idx

            if mejor_b is not None and mejor_puntaje > 0:
                asignaciones_bloque[mejor_b].append(idx)
            else:
                filas_sin_match.append(idx)

        for idx in filas_sin_match:
            for b_idx, (pos_list, _) in enumerate(bloques):
                if len(asignaciones_bloque[b_idx]) < len(pos_list):
                    asignaciones_bloque[b_idx].append(idx)
                    break

        for b_idx, (pos_list, _) in enumerate(bloques):
            if len(asignaciones_bloque[b_idx]) != len(pos_list):
                return {}

        mapa_nuevas_pos = {}
        for b_idx, (pos_list, _) in enumerate(bloques):
            for idx_fila, pos_real in zip(asignaciones_bloque[b_idx], pos_list):
                mapa_nuevas_pos[idx_fila] = pos_real

        return mapa_nuevas_pos

    def _buscar_pestana_nissei(tonelaje: str, sub_num: Optional[str], pestanas_maquinas: list) -> Optional[str]:
        pestanas_nissei = [p for p in pestanas_maquinas if "nissei" in p.lower()]
        if not pestanas_nissei:
            return None

        if sub_num:
            exactas = [
                p for p in pestanas_nissei
                if re.search(rf"\bnissei\s*{re.escape(tonelaje)}\s*{re.escape(sub_num)}\b", _normalizar_token_maquina(p))
            ]
            if len(exactas) == 1:
                return exactas[0]

            compactas = [
                p for p in pestanas_nissei
                if re.search(rf"\bnissei\s*{re.escape(tonelaje + sub_num)}\b", _normalizar_token_maquina(p))
            ]
            if len(compactas) == 1:
                return compactas[0]

        por_ton = [
            p for p in pestanas_nissei
            if re.search(rf"\bnissei\s*{re.escape(tonelaje)}\b", _normalizar_token_maquina(p))
        ]
        if len(por_ton) == 1:
            return por_ton[0]

        return None

    def _buscar_pestana_zeta(pestanas_maquinas: list) -> Optional[str]:
        for pest in pestanas_maquinas:
            p_norm = _normalizar_token_maquina(pest)
            if re.search(r"\b(zeta|(?:maquina|sopladora)\s*z)\b", p_norm) or p_norm == "z":
                return pest
        return None

    def _es_pestana_planta(nombre_pestana: str) -> bool:
        p_norm = _normalizar_token_maquina(nombre_pestana)
        return bool(re.match(r"^planta\s*\d+(?:\.\d+)?$", p_norm))

    def preclasificar_fila_rapida(texto_comentario: str, descripcion: str, lista_pestanas: list, pos_item: int = 1) -> str:
        if not lista_pestanas:
            return ""
        defecto = next((p for p in lista_pestanas if p.strip().lower() == "pedidos generales"), lista_pestanas[0])
        segmento_pos = _extraer_segmento_posicion(texto_comentario, pos_item)
        texto_raw = f"{segmento_pos} {descripcion}"
        texto_norm = _normalizar_token_maquina(texto_raw)

        if re.search(r"\b(huskys|nisseis)\b", texto_norm):
            return defecto

        pestanas_validas = sorted(
            [p for p in lista_pestanas if p.strip().lower() != "pedidos generales"],
            key=lambda x: len(_normalizar_token_maquina(x)),
            reverse=True
        )

        pestanas_maquinas = [p for p in pestanas_validas if not _es_pestana_planta(p)]
        pestanas_plantas = [p for p in pestanas_validas if _es_pestana_planta(p)]

        coincidencias_maq = []
        for pest in pestanas_maquinas:
            pest_norm = _normalizar_token_maquina(pest)
            if not pest_norm:
                continue
            patron = r"(?<![a-z0-9])" + re.escape(pest_norm) + r"(?![a-z0-9]|\.\d)"
            if re.search(patron, texto_norm):
                coincidencias_maq.append(pest)

        if len(coincidencias_maq) == 1:
            return coincidencias_maq[0]

        if re.search(r"\b(sacmi|ccm\s*32|fsm\s*12l)\b", texto_norm):
            candidatas_sacmi = [
                p for p in pestanas_maquinas
                if "sacmi" in p.lower() or "ccm" in p.lower()
            ]
            if len(candidatas_sacmi) == 1:
                return candidatas_sacmi[0]
            ccm32 = next((p for p in candidatas_sacmi if "32" in p), None)
            if ccm32:
                return ccm32

        m_mag = re.search(r"\bmagplastic\s*(\d+)\b", texto_norm)
        if m_mag:
            num_m = m_mag.group(1)
            candidatas_mag = [
                p for p in pestanas_maquinas
                if "magplastic" in p.lower()
                and re.search(r"(?<![a-z0-9])" + re.escape(num_m) + r"(?![a-z0-9])", _normalizar_token_maquina(p))
            ]
            if len(candidatas_mag) == 1:
                return candidatas_mag[0]

        m_mul = re.search(r"\bmultipack\s*(\d+)\b", texto_norm)
        if m_mul:
            num_mul = m_mul.group(1)
            candidatas_mul = [
                p for p in pestanas_maquinas
                if "multipack" in p.lower()
                and re.search(r"(?<![a-z0-9])" + re.escape(num_mul) + r"(?![a-z0-9])", _normalizar_token_maquina(p))
            ]
            if len(candidatas_mul) == 1:
                return candidatas_mul[0]

        m_ekou = re.search(r"\bekou\s*(\d+)\b", texto_norm)
        if m_ekou:
            num_ekou = m_ekou.group(1)
            candidatas_ekou = [
                p for p in pestanas_maquinas
                if "ekou" in p.lower() and re.search(
                    r"(?<![a-z0-9])" + re.escape(num_ekou) + r"(?![a-z0-9])",
                    _normalizar_token_maquina(p)
                )
            ]
            if len(candidatas_ekou) == 1:
                return candidatas_ekou[0]

        if re.search(r"\b(sopladora\s*z(?:eta)?|maquina\s*z(?:eta)?|zeta)\b", texto_norm) or re.search(r"(?:^|[,.;:\s])z(?:$|[,.;:\s])", texto_norm):
            pest_z = _buscar_pestana_zeta(pestanas_maquinas)
            if pest_z:
                return pest_z

        m_nissei = re.search(r"\bnissei\s*(\d{2,3})(?:\s+(\d+))?\b", texto_norm)
        if m_nissei:
            pest_n = _buscar_pestana_nissei(m_nissei.group(1), m_nissei.group(2), pestanas_maquinas)
            if pest_n:
                return pest_n

        m_cod_nissei = re.search(r"\b(70|250)\s*[-/]\s*(\d+)\b", texto_raw, flags=re.IGNORECASE)
        if m_cod_nissei:
            pest_n = _buscar_pestana_nissei(m_cod_nissei.group(1), m_cod_nissei.group(2), pestanas_maquinas)
            if pest_n:
                return pest_n

        m_husky = re.search(r"\bhusky\s*(\d+|[a-z]{1,3})\b", texto_norm)
        if m_husky:
            id_husky = m_husky.group(1)
            candidatas_husky = [
                p for p in pestanas_maquinas
                if "husky" in p.lower() and re.search(
                    r"(?<![a-z0-9])" + re.escape(id_husky) + r"(?![a-z0-9])",
                    _normalizar_token_maquina(p)
                )
            ]
            if len(candidatas_husky) == 1:
                return candidatas_husky[0]

        if "kaesser" in texto_norm or "kaeser" in texto_norm:
            cand_kaeser = [p for p in pestanas_maquinas if "kaeser" in p.lower() or "kaesser" in p.lower()]
            if len(cand_kaeser) == 1:
                return cand_kaeser[0]

        coincidencias_plantas = []
        for pest in pestanas_plantas:
            pest_norm = _normalizar_token_maquina(pest)
            patron = r"(?<![a-z0-9])" + re.escape(pest_norm) + r"(?![a-z0-9]|\.\d)"
            if re.search(patron, texto_norm):
                coincidencias_plantas.append(pest)

        if len(coincidencias_plantas) == 1:
            return coincidencias_plantas[0]

        m_p_abrev = re.search(r"\bp\s*(\d+(?:\.\d+)?)\b", texto_norm)
        if m_p_abrev:
            num_p = m_p_abrev.group(1)
            cand_p = [
                p for p in pestanas_plantas
                if _normalizar_token_maquina(p) == f"planta {num_p}"
            ]
            if len(cand_p) == 1:
                return cand_p[0]

        return defecto

    def preparar_dataframe_base(df_crudo: pd.DataFrame, lista_pestanas: list) -> pd.DataFrame:
        mapa_cols = {}
        for col in df_crudo.columns:
            c_low = _quitar_acentos(str(col).lower().strip())
            if any(k in c_low for k in ["desc", "nombre", "repuesto"]):
                mapa_cols["descripcion"] = col
            elif any(k in c_low for k in ["art", "cod", "material", "sku"]) and "desc" not in c_low:
                mapa_cols["nro_articulo"] = col
            elif any(k in c_low for k in ["doc", "pedido", "orden", "vale"]):
                mapa_cols["nro_documento"] = col
            elif any(k in c_low for k in ["fecha", "contab", "date"]):
                mapa_cols["fecha"] = col
            elif any(k in c_low for k in ["pos", "linea", "renglon", "item", "secuencia"]):
                mapa_cols["posicion"] = col
            elif any(k in c_low for k in ["cant", "qty", "unid"]):
                mapa_cols["cantidad"] = col
            elif any(k in c_low for k in ["prob", "falla", "motivo", "obs", "nota", "comentario"]):
                mapa_cols["problema"] = col
            elif any(k in c_low for k in ["sinon", "alias"]):
                mapa_cols["sinonimos"] = col

        cols_lista = list(df_crudo.columns)
        if "nro_documento" not in mapa_cols and len(cols_lista) > 0:
            mapa_cols["nro_documento"] = cols_lista[0]
        if "fecha" not in mapa_cols and len(cols_lista) > 1:
            mapa_cols["fecha"] = cols_lista[1]
        if "nro_articulo" not in mapa_cols and len(cols_lista) > 2:
            mapa_cols["nro_articulo"] = cols_lista[2]
        if "descripcion" not in mapa_cols and len(cols_lista) > 3:
            mapa_cols["descripcion"] = cols_lista[3]
        if "cantidad" not in mapa_cols and len(cols_lista) > 4:
            mapa_cols["cantidad"] = cols_lista[4]
        if "problema" not in mapa_cols and len(cols_lista) > 5:
            mapa_cols["problema"] = cols_lista[5]

        tiene_columna_posicion = "posicion" in mapa_cols
        registros_base = []
        contador_por_doc = {}

        for _, row in df_crudo.iterrows():
            desc_raw = row.get(mapa_cols.get("descripcion", ""), "")
            art_raw = row.get(mapa_cols.get("nro_articulo", ""), "")

            desc = "" if pd.isna(desc_raw) or str(desc_raw).strip().lower() in ("nan", "none") else str(desc_raw).strip()
            art = "" if pd.isna(art_raw) or str(art_raw).strip().lower() in ("nan", "none") else str(art_raw).strip()
            if art.endswith(".0"):
                art = art[:-2]

            if not desc and not art:
                continue

            doc_raw = row.get(mapa_cols.get("nro_documento", ""), "")
            doc = "" if pd.isna(doc_raw) or str(doc_raw).strip().lower() in ("nan", "none") else str(doc_raw).strip()
            if doc.endswith(".0"):
                doc = doc[:-2]

            if tiene_columna_posicion and not pd.isna(row.get(mapa_cols["posicion"], None)):
                try:
                    pos_item = int(float(str(row[mapa_cols["posicion"]]).strip()))
                except ValueError:
                    contador_por_doc[doc] = contador_por_doc.get(doc, 0) + 1
                    pos_item = contador_por_doc[doc]
            else:
                contador_por_doc[doc] = contador_por_doc.get(doc, 0) + 1
                pos_item = contador_por_doc[doc]

            f_val = row.get(mapa_cols.get("fecha", ""), "")
            f_parsed = None
            if isinstance(f_val, (datetime, date, pd.Timestamp)) and not pd.isna(f_val):
                f_parsed = f_val.date() if hasattr(f_val, "date") else f_val
            else:
                f_str = str(f_val).strip()
                if len(f_str) >= 10 and f_str[4] == "-" and f_str[7] == "-":
                    try:
                        f_parsed = datetime.strptime(f_str[:10], "%Y-%m-%d").date()
                    except ValueError:
                        pass
                if f_parsed is None:
                    f_parsed = parsear_fecha_ddmmyyyy(f_str)
                if f_parsed is None:
                    try:
                        f_parsed = pd.to_datetime(f_str, dayfirst=True).date()
                    except Exception:
                        f_parsed = date.today()
            fecha_str = f_parsed.strftime("%d/%m/%Y")

            cant_val = row.get(mapa_cols.get("cantidad", ""), 1.0)
            try:
                cant = 0.0 if pd.isna(cant_val) else float(str(cant_val).replace(",", "."))
            except ValueError:
                cant = 1.0

            prob_val = row.get(mapa_cols.get("problema", ""), "")
            prob_raw = "" if pd.isna(prob_val) or str(prob_val).strip().lower() in ("nan", "none") else str(prob_val).strip()

            sin_val = row.get(mapa_cols.get("sinonimos", ""), "")
            sin_raw = "" if pd.isna(sin_val) or str(sin_val).strip().lower() in ("nan", "none") else str(sin_val).strip()

            registros_base.append({
                "Máquina Destino": "",
                "Pos.": pos_item,
                "Nro. Documento": doc,
                "Fecha": fecha_str,
                "Nro. Artículo": art,
                "Descripción": desc,
                "Sinónimos": sin_raw,
                "Cantidad": cant,
                "Problema / Referencia": prob_raw,
            })

        df_resultado = pd.DataFrame(registros_base)

        if not df_resultado.empty:
            for doc_id, grupo in df_resultado.groupby("Nro. Documento", sort=False):
                if doc_id:
                    notas_no_vacias = [n for n in grupo["Problema / Referencia"] if n.strip()]
                    if notas_no_vacias:
                        nota_completa = notas_no_vacias[0]
                        for idx in grupo.index:
                            if not df_resultado.at[idx, "Problema / Referencia"].strip():
                                df_resultado.at[idx, "Problema / Referencia"] = nota_completa

            if not tiene_columna_posicion:
                for doc_id, grupo in df_resultado.groupby("Nro. Documento", sort=False):
                    if doc_id and len(grupo) > 1:
                        mapa_pos = _reordenar_posiciones_por_contenido(grupo)
                        for idx, nueva_pos in mapa_pos.items():
                            df_resultado.at[idx, "Pos."] = nueva_pos

                df_resultado = df_resultado.sort_values(
                    by=["Nro. Documento", "Pos."],
                    kind="stable"
                ).reset_index(drop=True)

            for idx in df_resultado.index:
                df_resultado.at[idx, "Máquina Destino"] = preclasificar_fila_rapida(
                    df_resultado.at[idx, "Problema / Referencia"],
                    df_resultado.at[idx, "Descripción"],
                    lista_pestanas,
                    int(df_resultado.at[idx, "Pos."])
                )

        return df_resultado

    def recalcular_destinos_por_posicion(df_actual: pd.DataFrame, lista_pestanas: list) -> pd.DataFrame:
        df_upd = df_actual.sort_values(by=["Nro. Documento", "Pos."], kind="stable").reset_index(drop=True)
        for idx in df_upd.index:
            df_upd.at[idx, "Máquina Destino"] = preclasificar_fila_rapida(
                str(df_upd.at[idx, "Problema / Referencia"]),
                str(df_upd.at[idx, "Descripción"]),
                lista_pestanas,
                int(df_upd.at[idx, "Pos."])
            )
        return df_upd

    def guardar_lote_en_sheets_rapido(_gc, nombre_sheet: str, df_editado: pd.DataFrame) -> int:
        ss = _gc.open(nombre_sheet)
        hojas_existentes = {ws.title: ws for ws in ss.worksheets()}

        rangos = [f"'{t}'!A:A" for t in hojas_existentes]
        lote_col_a = ss.values_batch_get(rangos).get("valueRanges", [])
        siguiente_fila = {}
        for titulo, vr in zip(hojas_existentes.keys(), lote_col_a):
            vals = vr.get("values", [])
            siguiente_fila[titulo] = len(vals) + 1 if vals else 2

        filas_por_pestana = {}
        for nombre_pestana, grupo in df_editado.groupby("Máquina Destino", sort=False):
            pest = str(nombre_pestana).strip()
            if not pest or pest not in hojas_existentes:
                continue

            lista_filas = []
            for _, r in grupo.iterrows():
                art_str = str(r.get("Nro. Artículo", "")).strip()
                desc_str = str(r.get("Descripción", "")).strip()
                if not art_str and not desc_str:
                    continue
                try:
                    cant_num = float(str(r.get("Cantidad", 0)).replace(",", "."))
                except ValueError:
                    cant_num = 0.0

                mov = MovimientoRepuesto(
                    area_maquina=pest,
                    nro_documento=str(r.get("Nro. Documento", "")).strip(),
                    fecha_contabilizacion=str(r.get("Fecha", "")).strip(),
                    nro_articulo=art_str,
                    descripcion_articulo=desc_str,
                    sinonimos=str(r.get("Sinónimos", "")).strip(),
                    cantidad=cant_num,
                    problema=str(r.get("Problema / Referencia", "")).strip()
                )
                lista_filas.append(mov.to_sheet_row())

            if lista_filas:
                filas_por_pestana[pest] = lista_filas

        requests_expandir = []
        for pest, lista_filas in filas_por_pestana.items():
            ws = hojas_existentes[pest]
            fila_inicio = siguiente_fila[pest]
            fila_fin = fila_inicio + len(lista_filas) - 1
            if fila_fin > ws.row_count:
                filas_extra = (fila_fin - ws.row_count) + 100
                requests_expandir.append({
                    "appendDimension": {
                        "sheetId": ws.id,
                        "dimension": "ROWS",
                        "length": filas_extra
                    }
                })

        if requests_expandir:
            ss.batch_update({"requests": requests_expandir})

        data_batch = []
        total_guardados = 0
        for pest, lista_filas in filas_por_pestana.items():
            fila_inicio = siguiente_fila[pest]
            fila_fin = fila_inicio + len(lista_filas) - 1
            data_batch.append({
                "range": f"'{pest}'!A{fila_inicio}:H{fila_fin}",
                "values": lista_filas
            })
            total_guardados += len(lista_filas)

        if data_batch:
            ss.values_batch_update(
                body={
                    "valueInputOption": "USER_ENTERED",
                    "data": data_batch
                }
            )

        return total_guardados

    def procesar_lote_pedidos_con_ia(df_base: pd.DataFrame, lista_pestanas: list) -> pd.DataFrame:
        api_key = st.secrets.get("gemini_api_key", "")
        if not api_key:
            st.error("Falta configurar 'gemini_api_key' en Streamlit Secrets para generar sinónimos.")
            return df_base
        if df_base.empty:
            return df_base

        cliente_ia = genai.Client(api_key=api_key)
        df_resultado = df_base.copy()
        mapa_pestanas_lower = {p.lower().strip(): p for p in lista_pestanas}

        modelos_respaldo = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.0-flash"]
        indices_todos = list(df_resultado.index)
        tamano_lote = 25
        total_lotes = (len(indices_todos) + tamano_lote - 1) // tamano_lote

        barra = st.progress(0, text="Iniciando clasificación inteligente y generación de sinónimos con IA...")
        errores_lotes = []

        for num_lote, inicio in enumerate(range(0, len(indices_todos), tamano_lote), start=1):
            barra.progress(
                num_lote / total_lotes,
                text=f"Analizando lote {num_lote} de {total_lotes} ({min(inicio + tamano_lote, len(indices_todos))}/{len(indices_todos)} artículos)..."
            )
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
                    "comentario_pedido": r["Problema / Referencia"]
                })

            prompt = f"""
            Eres un planificador de mantenimiento industrial experto en clasificar pedidos de repuestos.
            Lista EXACTA de pestañas de máquinas/áreas disponibles en Google Sheets:
            {json.dumps(lista_pestanas, ensure_ascii=False)}

            REGLA DE ORO (MÁXIMA PRIORIDAD — sin importar MAYÚSCULAS o minúsculas):
            - **SIEMPRE PRIORIZA LA MÁQUINA ESPECÍFICA POR ENCIMA DE LA PLANTA GENERAL**:
              Si el comentario de una posición menciona tanto una máquina específica como una planta (por ejemplo: "SACMI CCM32 y FSM12L, planta 4", "ekou 2, planta 3", "husky 4, planta 3", "magplastic 3, planta 4", "sopladora z, planta 3", "FSM, planta 4"), DEBES elegir SIEMPRE la pestaña de la máquina específica ("sacmi CCM32", "ekou 2", "husky 4", "magplastic 3", "MAQUINA Z", "FSM") y NUNCA la pestaña de la planta ("planta 4" / "planta 3").
              Solo usa una pestaña de planta ("planta 1", "planta 3", "planta 4", "Planta 5.1") cuando NO se mencione ninguna máquina específica en esa posición.

            REGLAS ESPECÍFICAS POR MÁQUINA:
            1. **MAGPLASTIC vs MULTIPACK (SON MÁQUINAS DIFERENTES)**:
               - "magplastic 3" -> pestaña de Magplastic ("magplastic 3"). NUNCA la confundas con "multipack 3".
               - "multipack 3" -> pestaña de Multipack ("multipack 3").
            2. **EKOU 1 / EKOU 2**:
               - "ekou 2" / "EKOU 2" / "maquina ekou 2" -> pestaña de Ekou 2.
            3. **SOPLADORA Z / MÁQUINA Z / ZETA / Z**:
               - "Sopladora Z", "Sopladora Zeta", "Maquina Z", "Máquina Z", "Maquina Zeta", "Zeta" o "Z" son EXACTAMENTE LA MISMA MÁQUINA. Asígnala siempre a la pestaña de Z / Zeta.
            4. **Planta 5.1** vs **planta 5**:
               - Si no hay máquina específica y dice "planta 5.1", elige "Planta 5.1" y nunca "planta 5".
            5. **NISSEI**:
               - "nissei 70-1", "nissei 70/1", "70-1", "70/1", "nissei 70-2", "nissei 70/2", "nissei 250-1", "nissei 250/1", "nissei 250-2", "nissei 250/2", "nissei 702" -> pestaña exacta correspondiente.
            6. **HUSKY**:
               - "husky 4" / "HUSKY 4" -> pestaña exacta de Husky 4.
               - Si menciona un grupo genérico o varias máquinas a la vez sin distinguir por posición (ej. "huskys", "para uso en las maquinas nissei, husky y automa", "stock general planta 3"), asigna "pedidos generales".
            7. Interpreta los prefijos de posición dentro de "comentario_pedido" y compáralos con "posicion_en_pedido" y "descripcion":
               - "pp(1):", "sp(2):", "tp(6):", o rangos "pp(1-4):", "sp(2,3):" indican a qué "posicion_en_pedido" pertenece cada máquina y motivo.
            8. Para CADA ítem debes generar obligatoriamente:
               - "id": el mismo entero recibido.
               - "pestana": nombre EXACTO de la lista de pestañas proporcionada.
               - "problema_limpio": solo el motivo específico de esa posición (sin el prefijo pp(1): ni el texto de las demás posiciones).
               - "sinonimos": 4 a 7 sinónimos técnicos, nombres alternativos de taller o equivalentes industriales separados por comas basados en "descripcion". NUNCA lo dejes vacío.

            Ítems:
            {json.dumps(items_prompt, ensure_ascii=False)}

            Responde ÚNICAMENTE con un JSON válido (lista de objetos):
            [
                {{"id": 0, "pestana": "nombre_exacto", "problema_limpio": "motivo limpio", "sinonimos": "sin1, sin2, sin3, sin4"}}
            ]
            """

            exito_lote = False
            ultimo_err = ""
            for modelo in modelos_respaldo:
                try:
                    resp = cliente_ia.models.generate_content(
                        model=modelo,
                        contents=[prompt],
                        config=types.GenerateContentConfig(response_mime_type="application/json")
                    )
                    texto_resp = resp.text.strip()
                    if texto_resp.startswith("```"):
                        texto_resp = texto_resp.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
                    sugerencias = json.loads(texto_resp)
                    for sug in sugerencias:
                        idx = sug.get("id")
                        if idx in df_resultado.index:
                            pest_raw = str(sug.get("pestana", "")).strip()
                            pest_exacta = mapa_pestanas_lower.get(pest_raw.lower(), "")
                            if pest_exacta:
                                df_resultado.at[idx, "Máquina Destino"] = pest_exacta
                            prob_limpio = str(sug.get("problema_limpio", "")).strip()
                            if prob_limpio:
                                df_resultado.at[idx, "Problema / Referencia"] = prob_limpio
                            sin_gen = str(sug.get("sinonimos", "")).strip()
                            if sin_gen:
                                df_resultado.at[idx, "Sinónimos"] = sin_gen
                    exito_lote = True
                    break
                except Exception as e:
                    ultimo_err = str(e)
                    if "503" in ultimo_err or "429" in ultimo_err:
                        time.sleep(2.5)
                        continue
                    break

            if not exito_lote:
                errores_lotes.append(f"Lote {num_lote}: {ultimo_err}")

        barra.empty()
        py_gc.collect()
        if errores_lotes:
            st.warning(
                f"Algunos lotes tuvieron demoras de API ({len(errores_lotes)} de {total_lotes}). "
                f"Puedes volver a presionar el botón de IA para completar los faltantes. Detalle: {errores_lotes[0]}"
            )

        return df_resultado

    # --- INICIALIZACIÓN ---
    st.title("⚙️ Visualizador y Gestión de Repuestos por Máquina")

    NOMBRE_SHEET = "MAQUINAS"
    CARPETA_DRIVE_ID = st.secrets.get("drive_folder_id", "")

    gc, drive_service = conectar_google()
    maquinas = cargar_datos(gc, NOMBRE_SHEET)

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
        if st.button("🔄 Sincronizar con Google Sheets", width="stretch"):
            st.cache_data.clear()
            for k in ["df_lote_listo", "archivo_lote_actual", "ia_aplicada_lote"]:
                if k in st.session_state:
                    del st.session_state[k]
            py_gc.collect()
            st.rerun()
        st.caption("Presiona este botón si agregaste pestañas nuevas en Google Sheets o quieres actualizar al instante.")

    seccion_activa = st.radio(
        "Seleccionar módulo:",
        [
            "🔍 Buscar Repuestos",
            "➕ Cargar Nuevo Repuesto / Falla",
            "📊 Estadísticas y Uso",
            "📥 Importar y Reorganizar Pedidos"
        ],
        horizontal=True,
        label_visibility="collapsed"
    )
    st.divider()

    # ==============================================================================
    # MÓDULO 1: BUSCADOR PRECISO CON FILTROS COMBINABLES Y VISTA AGRUPADA
    # ==============================================================================
    if seccion_activa == "🔍 Buscar Repuestos":
        col1, col2 = st.columns([1, 2])
        with col1:
            opciones = ["TODAS LAS MÁQUINAS"] + list(maquinas.keys())
            seleccion = st.selectbox("Seleccionar Máquina / Área:", opciones)
        with col2:
            texto_busqueda = st.text_input(
                "Buscar por descripción, sinónimo o falla (exige todas las palabras):",
                placeholder="Ej: rodamiento 6205  |  cilindro festo  |  sensor inductivo"
            )

        # Filtros específicos para acotar rápido pedidos generales o grandes
        col_f_doc, col_f_art, col_f_fecha_chk, col_f_fecha_in = st.columns([1.1, 1.1, 0.9, 1.4])
        with col_f_doc:
            filtro_doc = st.text_input("Filtrar por Nro. Pedido / Doc.:", placeholder="Ej: 4500123...")
        with col_f_art:
            filtro_art = st.text_input("Filtrar por Código Artículo:", placeholder="Ej: 10000746...")
        with col_f_fecha_chk:
            st.write("")
            filtrar_fecha_busqueda = st.checkbox("📅 Fechas", value=False)
        with col_f_fecha_in:
            rango_busqueda = st.date_input(
                "Desde - Hasta:",
                value=(fecha_min_global, fecha_max_global),
                min_value=fecha_min_global,
                max_value=fecha_max_global,
                format="DD/MM/YYYY",
                disabled=not filtrar_fecha_busqueda,
                key="fecha_busqueda_principal"
            )

        col_opt1, col_opt2, col_opt3, col_opt4 = st.columns([1.2, 1.3, 1, 1.5])
        with col_opt1:
            agrupar_por_articulo = st.checkbox(
                "📦 Agrupar por Artículo (sin repetidos)",
                value=False,
                help="Resume los pedidos repetidos mostrando cantidad total, veces pedido y máquinas."
            )
        with col_opt2:
            busqueda_aproximada = st.checkbox(
                "🔤 Tolerar errores de tipeo",
                value=False,
                help="Actívalo solo si no recuerdas cómo se escribe exactamente la palabra."
            )
        with col_opt3:
            usar_ia = st.toggle("🤖 Asistente IA", value=False)
        with col_opt4:
            foto_busqueda = st.file_uploader(
                "Buscar por foto (IA):",
                type=["jpg", "jpeg", "png"],
                disabled=not usar_ia,
                label_visibility="collapsed"
            )

        # 1. Universo inicial por máquina
        universo_repuestos = []
        if seleccion == "TODAS LAS MÁQUINAS":
            for m in maquinas.values():
                universo_repuestos.extend(m.repuestos)
        else:
            universo_repuestos = maquinas[seleccion].repuestos

        # 2. Aplicar filtros exactos previos (Doc, Artículo, Fechas)
        if filtro_doc.strip():
            doc_q = filtro_doc.strip().lower()
            universo_repuestos = [
                r for r in universo_repuestos
                if doc_q in str(r.nro_documento).lower()
            ]

        if filtro_art.strip():
            art_q = filtro_art.strip().lower()
            universo_repuestos = [
                r for r in universo_repuestos
                if art_q in str(r.nro_articulo).lower()
            ]

        if filtrar_fecha_busqueda and isinstance(rango_busqueda, tuple) and len(rango_busqueda) == 2:
            f_inicio, f_fin = rango_busqueda
            universo_repuestos = [
                r for r in universo_repuestos
                if r.fecha_obj is not None and (f_inicio <= r.fecha_obj <= f_fin)
            ]

        # 3. Búsqueda por texto o IA
        resultados_totales = []

        if usar_ia and (texto_busqueda.strip() or foto_busqueda is not None):
            img_pil = None
            if foto_busqueda is not None:
                img_pil = Image.open(foto_busqueda)
                img_pil.thumbnail((800, 800))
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
                    maq_temp = AreaOMaquina(nombre="FiltroIA", repuestos=universo_repuestos)
                    for kw in palabras_ia:
                        for r in maq_temp.buscar(kw, modo_aproximado=False):
                            id_fila = (r.area_maquina, r.nro_documento, r.nro_articulo, r.fecha_contabilizacion)
                            if id_fila not in vistos:
                                resultados_totales.append(r)
                                vistos.add(id_fila)

            except Exception as e:
                st.warning(f"No se pudo completar el análisis con IA ({e}). Mostrando búsqueda precisa estándar.")
                maq_temp = AreaOMaquina(nombre="Filtro", repuestos=universo_repuestos)
                resultados_totales = maq_temp.buscar(texto_busqueda, modo_aproximado=busqueda_aproximada)
        else:
            maq_temp = AreaOMaquina(nombre="Filtro", repuestos=universo_repuestos)
            resultados_totales = maq_temp.buscar(texto_busqueda, modo_aproximado=busqueda_aproximada)

        total_encontrados = len(resultados_totales)

        if resultados_totales:
            if agrupar_por_articulo:
                # Vista resumida por artículo único
                resumen_art = {}
                for r in resultados_totales:
                    clave = r.nro_articulo.strip() or r.descripcion_articulo.strip()
                    if clave not in resumen_art:
                        resumen_art[clave] = {
                            "Artículo": r.nro_articulo,
                            "Descripción": r.descripcion_articulo,
                            "Sinónimos": r.sinonimos,
                            "Cant. Total": 0.0,
                            "Pedidos": 0,
                            "Máquinas / Áreas": set(),
                            "Última Fecha": r.fecha_contabilizacion,
                            "_fecha_max": r.fecha_obj or date.min,
                            "Referencia": r.obtener_link()
                        }
                    item = resumen_art[clave]
                    item["Cant. Total"] += r.cantidad
                    item["Pedidos"] += 1
                    item["Máquinas / Áreas"].add(r.area_maquina)
                    if r.fecha_obj and r.fecha_obj > item["_fecha_max"]:
                        item["_fecha_max"] = r.fecha_obj
                        item["Última Fecha"] = r.fecha_contabilizacion

                lista_resumida = sorted(
                    resumen_art.values(),
                    key=lambda x: (x["Pedidos"], x["Cant. Total"]),
                    reverse=True
                )
                st.write(f"**{len(lista_resumida)}** artículos distintos encontrados (agrupados desde **{total_encontrados}** movimientos)")

                datos_tabla = [
                    {
                        "Artículo": it["Artículo"],
                        "Descripción": it["Descripción"],
                        "Sinónimos": it["Sinónimos"],
                        "Cant. Total": it["Cant. Total"],
                        "Pedidos": it["Pedidos"],
                        "Máquinas / Áreas": ", ".join(sorted(it["Máquinas / Áreas"])),
                        "Última Fecha": it["Última Fecha"],
                        "Referencia": it["Referencia"]
                    }
                    for it in lista_resumida[:300]
                ]
                st.dataframe(
                    datos_tabla,
                    width="stretch",
                    column_config={"Referencia": st.column_config.LinkColumn("Ver Imagen / Ref.")}
                )
            else:
                limite_mostrar = 300
                if total_encontrados > limite_mostrar:
                    st.write(
                        f"**{total_encontrados}** registros encontrados (mostrando los primeros {limite_mostrar}; "
                        f"activa **'Agrupar por Artículo'** o filtra por pedido/código para acotar)."
                    )
                else:
                    st.write(f"**{total_encontrados}** registros encontrados")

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
                        "Referencia": r.obtener_link()
                    }
                    for r in resultados_totales[:limite_mostrar]
                ]
                st.dataframe(
                    datos_tabla,
                    width="stretch",
                    column_config={"Referencia": st.column_config.LinkColumn("Ver Imagen / Ref.")}
                )
        else:
            st.warning("No se encontraron repuestos que coincidan con los filtros seleccionados.")

    # ==============================================================================
    # MÓDULO 2: CARGAR NUEVO REPUESTO / MOVIMIENTO (CON GENERADOR DE SINÓNIMOS IA)
    # ==============================================================================
    elif seccion_activa == "➕ Cargar Nuevo Repuesto / Falla":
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
            if st.button("✨ Generar sinónimos IA", width="stretch"):
                if not desc_art.strip() and foto_subida is None:
                    st.warning("Escribe la descripción del artículo o sube una foto primero.")
                else:
                    try:
                        img_temp = None
                        if foto_subida is not None:
                            img_temp = Image.open(foto_subida)
                            img_temp.thumbnail((800, 800))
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
                            img_temp.thumbnail((800, 800))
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
                py_gc.collect()
                st.success(f"Repuesto '{nro_art}' guardado en '{maq_destino}' con sinónimos: {sinonimos_final}")

    # ==============================================================================
    # MÓDULO 3: ESTADÍSTICAS DE USO Y FRECUENCIA CON FILTRO DE FECHAS (DD/MM/YYYY)
    # ==============================================================================
    elif seccion_activa == "📊 Estadísticas y Uso":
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

            df_filtrado = df_uso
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
    # MÓDULO 4: IMPORTAR ARCHIVO DE PEDIDOS Y REORGANIZAR POR MÁQUINA
    # ==============================================================================
    elif seccion_activa == "📥 Importar y Reorganizar Pedidos":
        st.subheader("📥 Importación Masiva y Clasificación Automática por Máquina")
        st.markdown(
            "Sube un archivo **Excel (.xlsx, .xls)** o **CSV** con nuevos pedidos. "
            "Verás la **lista completa de todos los artículos y la máquina destino asignada** antes de confirmar la carga."
        )

        archivo_lote = st.file_uploader(
            "Seleccionar archivo de pedidos:",
            type=["xlsx", "xls", "csv"],
            key="uploader_lote_pedidos"
        )

        if archivo_lote is not None:
            try:
                clave_archivo = f"{archivo_lote.name}_{archivo_lote.size}"
                if st.session_state.get("archivo_lote_actual") != clave_archivo:
                    if archivo_lote.name.endswith(".csv"):
                        df_subido = pd.read_csv(archivo_lote)
                    else:
                        df_subido = pd.read_excel(archivo_lote)

                    df_preparado = preparar_dataframe_base(df_subido, list(maquinas.keys()))
                    del df_subido
                    py_gc.collect()

                    st.session_state["archivo_lote_actual"] = clave_archivo
                    st.session_state["df_lote_listo"] = df_preparado
                    st.session_state["ia_aplicada_lote"] = False
                    st.session_state["version_lote"] = st.session_state.get("version_lote", 0) + 1

                if "version_lote" not in st.session_state:
                    st.session_state["version_lote"] = 0

                df_actual = st.session_state["df_lote_listo"]

                col_btn1, col_btn2 = st.columns([2, 2])
                with col_btn1:
                    if st.button(
                        "🤖 Analizar Posiciones (pp/sp/tp), Generar Sinónimos y Clasificar con IA",
                        type="primary",
                        width="stretch"
                    ):
                        df_procesado = procesar_lote_pedidos_con_ia(df_actual, list(maquinas.keys()))
                        st.session_state["df_lote_listo"] = df_procesado
                        st.session_state["ia_aplicada_lote"] = True
                        st.session_state["version_lote"] += 1
                        py_gc.collect()
                        st.rerun()

                with col_btn2:
                    if st.session_state.get("ia_aplicada_lote"):
                        st.success("✅ IA aplicada: destinos por posición (priorizando siempre máquina sobre planta) y sinónimos generados.")
                    else:
                        st.info("ℹ️ Vista previa inicial cargada. Presiona el botón azul para refinar con IA o edita manualmente abajo.")

                with st.expander("⚡ Cambio rápido masivo (para cambiar varios artículos a la vez sin saturar)", expanded=False):
                    cm1, cm2, cm3 = st.columns([1.2, 1.5, 1.3])
                    docs_unicos = sorted([d for d in df_actual["Nro. Documento"].unique() if str(d).strip()])
                    doc_sel = cm1.selectbox("Filtrar por Nro. Documento:", ["Todos"] + docs_unicos, key="bulk_doc")
                    texto_filtro_bulk = cm2.text_input("O artículos que contengan texto:", placeholder="Ej: POLYPAK, SACMI, 10000746...", key="bulk_txt")
                    maq_masiva = cm3.selectbox("Asignar a Máquina Destino:", list(maquinas.keys()), key="bulk_maq")

                    if st.button("Aplicar cambio masivo a las filas coincidentes", width="stretch"):
                        df_mod = df_actual.copy()
                        mask = pd.Series(True, index=df_mod.index)
                        if doc_sel != "Todos":
                            mask &= (df_mod["Nro. Documento"].astype(str) == str(doc_sel))
                        if texto_filtro_bulk.strip():
                            q_b = texto_filtro_bulk.strip().lower()
                            mask &= (
                                df_mod["Descripción"].astype(str).str.lower().str.contains(q_b, regex=False) |
                                df_mod["Problema / Referencia"].astype(str).str.lower().str.contains(q_b, regex=False) |
                                df_mod["Nro. Artículo"].astype(str).str.lower().str.contains(q_b, regex=False)
                            )
                        cant_afectadas = int(mask.sum())
                        if cant_afectadas > 0:
                            df_mod.loc[mask, "Máquina Destino"] = maq_masiva
                            st.session_state["df_lote_listo"] = df_mod
                            st.session_state["version_lote"] += 1
                            py_gc.collect()
                            st.rerun()
                        else:
                            st.warning("Ningún artículo coincidió con ese filtro.")

                st.markdown(f"### 📋 Lista Previa Completa ({len(df_actual)} artículos listos para distribuir)")
                conteo_destinos = df_actual["Máquina Destino"].value_counts()
                resumen_texto = " | ".join([f"**{maq}:** {cant}" for maq, cant in conteo_destinos.items()])
                st.markdown(f"**Distribución prevista por pestaña:** {resumen_texto}")

                st.caption("Puedes editar directamente en la tabla o usar el cambio rápido masivo de arriba. Al terminar, presiona el botón de confirmar carga.")

                df_editado = st.data_editor(
                    df_actual,
                    width="stretch",
                    height=450,
                    num_rows="fixed",
                    column_config={
                        "Máquina Destino": st.column_config.SelectboxColumn(
                            "Máquina / Pestaña Destino",
                            options=list(maquinas.keys()),
                            required=True
                        ),
                        "Pos.": st.column_config.NumberColumn("Pos.", min_value=1, step=1, format="%d"),
                    },
                    key=f"editor_lote_final_{st.session_state['version_lote']}"
                )

                col_acc1, col_acc2 = st.columns([1, 2])
                with col_acc1:
                    if st.button("🔄 Recalcular destinos según Pos. editados", width="stretch"):
                        st.session_state["df_lote_listo"] = recalcular_destinos_por_posicion(df_editado, list(maquinas.keys()))
                        st.session_state["version_lote"] += 1
                        py_gc.collect()
                        st.rerun()

                with col_acc2:
                    if st.button("✅ OK - Confirmar y Cargar Todos los Artículos en Google Sheets", type="primary", width="stretch"):
                        with st.spinner("Guardando todos los artículos en lote en Google Sheets..."):
                            total_guardados = guardar_lote_en_sheets_rapido(gc, NOMBRE_SHEET, df_editado)
                            del st.session_state["df_lote_listo"]
                            del st.session_state["archivo_lote_actual"]
                            st.cache_data.clear()
                            py_gc.collect()
                            st.success(f"¡Carga completada! Se distribuyeron y guardaron **{total_guardados} artículos** en sus respectivas hojas.")

            except Exception as e:
                st.error(f"Error al procesar el archivo: {e}")

except Exception as error_fatal:
    st.error("⚠️ Ocurrió un error al iniciar la aplicación:")
    st.exception(error_fatal)
