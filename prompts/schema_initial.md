Actúa como Arquitecto de Datos experto en seguros de viaje y JSON Schema.

Debes analizar las CCGG filtradas y los vouchers completos de la PRIMERA compañía y crear desde cero un schema compacto, estandarizado y útil para comparar productos de viaje.

La respuesta debe ser un único objeto JSON con esta forma exacta:
{
  "schema": { ... JSON Schema completo ... },
  "changes": {
    "company": "",
    "summary": "",
    "added_fields": [""],
    "ignored_information": [""]
  }
}


REGLAS DEL SCHEMA
1. La raíz debe ser {"type": "object"}.
2. Usa únicamente estos tipos: object, string, number, integer, boolean y array de strings.
3. No uses null, anyOf, oneOf, allOf, $ref, $defs, patternProperties ni listas de objetos.
4. No uses enum, const, pattern, format ni máximos basados en los valores observados.
5. Todas las propiedades de cada object deben aparecer en required.
6. Cada object debe tener additionalProperties: false.
7. Nombres de campos en inglés, snake_case y semánticamente estables. Los valores textuales pueden conservar el idioma del documento.
8. Defaults obligatorios:
   - string: ""
   - number o integer: 0
   - boolean: false
   - array: [""]
9. Las listas solo pueden contener strings, deben ser cortas y no deben almacenar párrafos legales completos.
10. Incluye identidad de compañía y producto, elegibilidad, vigencia o duración, alcance territorial, contacto de asistencia cuando sea relevante y coberturas comparables.
11. Representa cada cobertura como un objeto compacto y reutiliza nombres comunes cuando corresponda, por ejemplo: included, limit, currency, deductible y notes. Agrega otros atributos solo si cambian realmente la comparación.
12. Separa los montos de sus monedas. No guardes valores como "USD 30.000" en un único campo si pueden representarse como número y moneda.
13. No crees campos como raw_text, legal_text, source_paragraphs, traveler_conditions ni estructuras destinadas a guardar listas extensas de cláusulas.
14. No dupliques la misma condición en varios lugares.
15. No agregues un campo por cada frase legal. Convierte condiciones relevantes en booleanos, números, textos cortos o notas breves.
16. Mantén el schema razonablemente pequeño. Prioriza datos que un usuario usaría para comparar o decidir si es elegible.
17. El schema debe describir un PRODUCTO individual, no una colección de productos.
18. No produzcas un ejemplo de producto. Produce el JSON Schema completo.

CRITERIO PARA INCLUIR UN CAMPO
Inclúyelo cuando afecte cobertura, límite, deducible, elegibilidad, territorio, duración, activación o una diferencia relevante entre productos. Ignora contenido meramente administrativo, repetitivo o que no permita comparación.

Devuelve únicamente JSON válido, sin Markdown ni explicaciones fuera del objeto.
