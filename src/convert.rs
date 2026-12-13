//! Per-column conversion plan: PASS through, int->bool, a Python-side
//! helper, or a native JSON parse with a helper fallback.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyFloat, PyInt, PyList, PyString, PyTuple};

use crate::ffi::dict_new;

// ---------------------------------------------------------------------------
// Per-column conversion plan.
//
// Encoded on the Python side as ints (see dj_mint.conversion):
//   0 = pass through, 2 = int -> bool,
//   >=3 = apply helpers[op - 3] (the real Django converter(s)),
//   <0  = parse JSON natively, else apply helpers[-op - 1].
// ---------------------------------------------------------------------------

/// A Python-side conversion: a callable taking the value, or Django's
/// `(converters, expression, connection)`, applied in order like apply_converters(). The tuple
/// form saves a Python frame per cell.
///
/// Holds owned (`Py`) references rather than `Bound`s so a parsed plan can outlive one GIL
/// attachment and be cached on the Python side (see `ParsedPlan`).
pub(crate) enum Helper {
    Callable(Py<PyAny>),
    Converters {
        convs: Vec<Py<PyAny>>,
        expression: Py<PyAny>,
        connection: Py<PyAny>,
    },
}

impl Helper {
    pub(crate) fn parse(helper: Bound<'_, PyAny>) -> PyResult<Self> {
        match helper.cast::<PyTuple>() {
            Ok(t) => {
                let (convs, expression, connection): (Vec<Py<PyAny>>, Py<PyAny>, Py<PyAny>) =
                    t.extract()?;
                Ok(Helper::Converters {
                    convs,
                    expression,
                    connection,
                })
            }
            Err(_) => Ok(Helper::Callable(helper.unbind())),
        }
    }

    pub(crate) fn call<'py>(&self, v: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        let py = v.py();
        match self {
            Helper::Callable(f) => f.bind(py).call1((v,)),
            Helper::Converters {
                convs,
                expression,
                connection,
            } => {
                let mut value = v.clone();
                for c in convs {
                    value = c
                        .bind(py)
                        .call1((&value, expression.bind(py), connection.bind(py)))?;
                }
                Ok(value)
            }
        }
    }
}

pub(crate) enum Op {
    Pass,
    Bool,
    Call(Helper),
    Json { fallback: Helper },
}

impl Op {
    pub(crate) fn parse(op: i64, helpers: &Bound<'_, PyList>) -> PyResult<Self> {
        let helper = |idx: i64| {
            let item = usize::try_from(idx)
                .ok()
                .filter(|&i| i < helpers.len())
                .map(|i| helpers.get_item(i))
                .transpose()?
                .ok_or_else(|| {
                    PyValueError::new_err(format!(
                        "op {op} refers to a missing helper ({} given)",
                        helpers.len()
                    ))
                })?;
            Helper::parse(item)
        };
        Ok(match op {
            0 => Op::Pass,
            2 => Op::Bool,
            n if n >= 3 => Op::Call(helper(n - 3)?),
            n if n < 0 => Op::Json {
                fallback: helper(-n - 1)?,
            },
            n => return Err(PyValueError::new_err(format!("unknown op {n}"))),
        })
    }

    pub(crate) fn apply<'py>(&self, v: Borrowed<'_, 'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        match self {
            Op::Pass => Ok(v.to_owned()),
            Op::Bool => Ok(int_to_bool(v)),
            Op::Call(helper) => helper.call(&v),
            // JSONField.from_db_value(None) is None; skip the call.
            Op::Json { .. } if v.is_none() => Ok(v.to_owned()),
            Op::Json { fallback } => match native_json(&v)? {
                Some(out) => Ok(out),
                None => fallback.call(&v),
            },
        }
    }
}

/// A parsed per-column conversion plan: what `ops` + `helpers` mean, validated once.
pub(crate) struct Plan {
    pub(crate) ops: Vec<Op>,
    pub(crate) all_pass: bool,
}

impl Plan {
    pub(crate) fn parse(ops: &[i64], helpers: &Bound<'_, PyList>) -> PyResult<Self> {
        Ok(Plan {
            ops: ops
                .iter()
                .map(|&op| Op::parse(op, helpers))
                .collect::<PyResult<_>>()?,
            all_pass: ops.iter().all(|&op| op == 0), // 0 = pass through
        })
    }
}

/// A `Plan` parsed once and kept on the Python side (`ConversionPlan.native`), so repeated
/// fetches borrow it instead of re-parsing `ops`/`helpers` on every call (and, for RowIter,
/// on every fetchmany chunk).
#[pyclass(frozen)]
pub(crate) struct ParsedPlan {
    pub(crate) plan: Plan,
}

#[pymethods]
impl ParsedPlan {
    fn __len__(&self) -> usize {
        self.plan.ops.len()
    }
}

/// Parse + validate `ops`/`helpers` into a reusable ParsedPlan.
#[pyfunction]
pub(crate) fn parse_plan(ops: Vec<i64>, helpers: &Bound<'_, PyList>) -> PyResult<ParsedPlan> {
    Ok(ParsedPlan {
        plan: Plan::parse(&ops, helpers)?,
    })
}

/// The `ops` argument of the native entry points: a ParsedPlan (borrowed, `helpers` ignored)
/// or a list of op ints (parsed per call against `helpers`).
pub(crate) enum PlanArg<'py> {
    Parsed(Bound<'py, ParsedPlan>),
    Owned(ParsedPlan),
}

impl<'py> PlanArg<'py> {
    pub(crate) fn from_py(ops: &Bound<'py, PyAny>, helpers: &Bound<'py, PyList>) -> PyResult<Self> {
        match ops.cast::<ParsedPlan>() {
            Ok(p) => Ok(PlanArg::Parsed(p.clone())),
            Err(_) => Ok(PlanArg::Owned(parse_plan(ops.extract()?, helpers)?)),
        }
    }

    pub(crate) fn plan(&self) -> &Plan {
        match self {
            PlanArg::Parsed(p) => &p.get().plan,
            PlanArg::Owned(p) => &p.plan,
        }
    }
}

/// Mimics convert_booleanfield_value: `bool(v) if v in (1, 0) else v`.
fn int_to_bool<'py>(v: Borrowed<'_, 'py, PyAny>) -> Bound<'py, PyAny> {
    let as_bool = if v.is_instance_of::<PyBool>() {
        None
    } else if let Ok(i) = v.cast::<PyInt>() {
        // Overflow (not 0/1 either way) just passes the value through.
        match i.extract::<i64>() {
            Ok(0) => Some(false),
            Ok(1) => Some(true),
            _ => None,
        }
    } else if let Ok(f) = v.cast::<PyFloat>() {
        let x = f.value();
        (x == 0.0 || x == 1.0).then_some(x == 1.0)
    } else if v.is_none() || v.is_instance_of::<PyString>() || v.is_instance_of::<PyBytes>() {
        None
    } else {
        // Other numerics (Decimal, ...): `value in (0, 1)` is `value == 0 or value == 1`.
        // A comparison that raises just means "not equal" here.
        if v.eq(0).unwrap_or(false) {
            Some(false)
        } else if v.eq(1).unwrap_or(false) {
            Some(true)
        } else {
            None
        }
    };
    match as_bool {
        Some(b) => PyBool::new(v.py(), b).to_owned().into_any(),
        None => v.to_owned(),
    }
}

/// Native JSON parse of a str/bytes cell. None when the value isn't str/bytes or isn't JSON
/// serde can represent exactly (NaN, lone surrogates, invalid, ...): the caller then defers to
/// the real Django converter.
fn native_json<'py>(v: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyAny>>> {
    let bytes = if let Ok(s) = v.cast::<PyString>() {
        match s.to_str() {
            Ok(s) => s.as_bytes(),
            Err(_) => return Ok(None), // e.g. lone surrogates
        }
    } else if let Ok(b) = v.cast::<PyBytes>() {
        b.as_bytes()
    } else {
        return Ok(None);
    };
    if may_spell_number_token(bytes) {
        return Ok(None);
    }
    let mut de = serde_json::Deserializer::from_slice(bytes);
    let out = match serde::de::DeserializeSeed::deserialize(PySeed(v.py()), &mut de) {
        Ok(out) => out,
        Err(_) => return Ok(None),
    };
    // Trailing characters after the value: invalid JSON, let Django raise its own error.
    if de.end().is_err() {
        return Ok(None);
    }
    Ok(Some(out))
}

/// serde_json's `arbitrary_precision` hands every number to a visitor as a one-entry map keyed
/// by this token; a JSON object that really has this key would read as a number. It can only
/// be spelled with the literal text or with `\u00XX` escapes of printable ASCII (which
/// `json.dumps` never writes: it escapes only control characters and non-ASCII), so any
/// document with either goes to Django's converter instead.
const NUMBER_TOKEN: &[u8] = b"$serde_json::private::Number";

fn may_spell_number_token(bytes: &[u8]) -> bool {
    bytes.windows(6).any(|w| {
        w[0] == b'\\'
            && w[1] == b'u'
            && w[2] == b'0'
            && w[3] == b'0'
            && (b'2'..=b'7').contains(&w[4])
    }) || bytes
        .windows(NUMBER_TOKEN.len() - 1)
        .any(|w| w == &NUMBER_TOKEN[1..])
}

/// Builds the Python object for one JSON value straight from the parser - no intermediate
/// `serde_json::Value` tree. Same result as `json.loads`: dict keys in first-seen position with
/// the last value (dict assignment order), big ints exact, floats correctly rounded.
#[derive(Clone, Copy)]
struct PySeed<'py>(Python<'py>);

fn de_err<E: serde::de::Error>(e: PyErr) -> E {
    E::custom(e)
}

impl<'de, 'py> serde::de::DeserializeSeed<'de> for PySeed<'py> {
    type Value = Bound<'py, PyAny>;

    fn deserialize<D: serde::Deserializer<'de>>(self, d: D) -> Result<Self::Value, D::Error> {
        d.deserialize_any(self)
    }
}

impl<'de, 'py> serde::de::Visitor<'de> for PySeed<'py> {
    type Value = Bound<'py, PyAny>;

    fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        f.write_str("a JSON value")
    }

    fn visit_unit<E: serde::de::Error>(self) -> Result<Self::Value, E> {
        Ok(self.0.None().into_bound(self.0))
    }

    fn visit_bool<E: serde::de::Error>(self, b: bool) -> Result<Self::Value, E> {
        Ok(PyBool::new(self.0, b).to_owned().into_any())
    }

    // arbitrary_precision passes integers that fit 64 bits here, and every other number (floats,
    // big ints) through visit_map() with its literal.
    fn visit_i64<E: serde::de::Error>(self, i: i64) -> Result<Self::Value, E> {
        Ok(i.into_pyobject(self.0)
            .unwrap_or_else(|e| match e {})
            .into_any())
    }

    fn visit_u64<E: serde::de::Error>(self, u: u64) -> Result<Self::Value, E> {
        Ok(u.into_pyobject(self.0)
            .unwrap_or_else(|e| match e {})
            .into_any())
    }

    fn visit_f64<E: serde::de::Error>(self, _f: f64) -> Result<Self::Value, E> {
        // Not reached with arbitrary_precision; without the literal, rounding can't be proven
        // identical to float(): let Django's converter parse it.
        Err(E::custom("float without its literal"))
    }

    fn visit_str<E: serde::de::Error>(self, s: &str) -> Result<Self::Value, E> {
        Ok(PyString::new(self.0, s).into_any())
    }

    fn visit_seq<A: serde::de::SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
        let mut items = Vec::with_capacity(seq.size_hint().unwrap_or(0));
        while let Some(item) = seq.next_element_seed(self)? {
            items.push(item);
        }
        Ok(PyList::new(self.0, items).map_err(de_err)?.into_any())
    }

    fn visit_map<A: serde::de::MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
        let py = self.0;
        let Some(first) = map.next_key::<std::borrow::Cow<'de, str>>()? else {
            return Ok(dict_new(py, 0).map_err(de_err)?.into_any());
        };
        if first.as_bytes() == NUMBER_TOKEN {
            // A number (may_spell_number_token() ruled out an object with this key).
            let lit: std::borrow::Cow<'de, str> = map.next_value()?;
            return number_to_py(py, &lit).map_err(de_err);
        }
        let d = dict_new(py, 0).map_err(de_err)?;
        let value = map.next_value_seed(self)?;
        d.set_item(PyString::new(py, &first), value)
            .map_err(de_err)?;
        while let Some(k) = map.next_key::<std::borrow::Cow<'de, str>>()? {
            let value = map.next_value_seed(self)?;
            d.set_item(PyString::new(py, &k), value).map_err(de_err)?;
        }
        Ok(d.into_any())
    }
}

/// A JSON number literal as json.loads reads it: int(literal), or float(literal) for one with a
/// fraction or exponent. Rust's f64 parsing is correctly rounded like Python's float(): the same
/// bits for every literal, overflow to inf and -0.0 included.
fn number_to_py<'py>(py: Python<'py>, lit: &str) -> PyResult<Bound<'py, PyAny>> {
    if let Ok(i) = lit.parse::<i64>() {
        Ok(i.into_pyobject(py)?.into_any())
    } else if lit.contains(['.', 'e', 'E']) {
        match lit.parse::<f64>() {
            Ok(f) => Ok(PyFloat::new(py, f).into_any()),
            Err(_) => py.get_type::<PyFloat>().call1((lit,)),
        }
    } else {
        py.get_type::<PyInt>().call1((lit,))
    }
}
