#!/usr/bin/env python3
import os, re, sys, itertools, numbers
import typing
from ctypes import *
import clang.cindex
from dataclasses import dataclass, field

def get_cursor_kind_name(kind):
    """Returns the name of the cursor kind."""
    return clang.cindex.CursorKind(kind).name

class EvalResult(clang.cindex.ClangObject):
    def __init__(self, ptr):
        self.ptr = self._as_parameter_ = ptr

    @staticmethod
    def from_result(res, fn, args):
        if not res:
            return None
        return EvalResult(res)

    def from_param(self):
        return self._as_parameter_

    def __del__(self):
        clang.cindex.conf.lib.clang_EvalResult_dispose(self)

    def as_unsigned(self):
        return clang.cindex.conf.lib.clang_EvalResult_getAsUnsigned(self)

    def kind(self):
        return clang.cindex.conf.lib.clang_EvalResult_getKind(self)
# typedef enum {
#   CXEval_Int = 1,
#   CXEval_Float = 2,
#   CXEval_ObjCStrLiteral = 3,
#   CXEval_StrLiteral = 4,
#   CXEval_CFStr = 5,
#   CXEval_Other = 6,
#   CXEval_UnExposed = 0
# } CXEvalResultKind;


# C integer literal: hex / octal / decimal digits, optional u/l suffixes (not captured)
_c_int = r'(0[xX][\dA-Fa-f]+|\d+)(?:[uU](?:ll|LL|[lL])?|(?:ll|LL|[lL])[uU]?)?'
r_number:re.Pattern = re.compile(rf'\(\s*{_c_int}\s*\)$|{_c_int}$')
r_type_number:re.Pattern = re.compile(rf'\(\s*\(\s*([A-Za-z]\w*)\s*\)\s*{_c_int}\s*\)$')

def _c_int_value(digits:str) -> int:
    if digits[:2] in ('0x', '0X'):
        return int(digits, 16)
    if len(digits) > 1 and digits[0] == '0':
        return int(digits, 8)
    return int(digits, 10)

def parse_number(val:str):
    # value
    # ( value )
    # ( (type) value )
    val = val.strip()
    if (m := r_type_number.match(val)):
        type, digits = m[1], m[2]
        if type not in ('uint32_t',):
            raise ValueError(f'unable to parse type in "{val}"')
    elif (m := r_number.match(val)):
        digits = m[1] if m[1] is not None else m[2]
    else:
        raise ValueError(f'unable to parse digit in "{val}"')

    return _c_int_value(digits)

@dataclass
class Emitter_C:

    _current_module:str = None
    # _reg_groups=[]

    def do_prefix(self):
        pfx = """#ifndef EEL_GEN_MSPM0_CPP_ENUMS_INCLUDED_
#define EEL_GEN_MSPM0_CPP_ENUMS_INCLUDED_

#include <ti/devices/msp/msp.h>
#include <cstddef>

"""
        print(pfx)

    def do_suffix(self):
        sfx = """
#endif // EEL_GEN_MSP_CPP_ENUMS_INCLUDED_"""
        print(sfx)

    def begin_register(self, reg_name:str|None, group_name:str|None = None):
        # self.reg_groups.append(group_name)
        if reg_name != None or group_name != None:
            grp_str = (group_name + ('::' if reg_name != None else '')) if group_name else ''
            reg_str = reg_name if reg_name else ''
            print(f'namespace {grp_str}{reg_str} {{')
            self._ns_began = True
        else:
            self._ns_began = False

    def end_register(self):
        if self._ns_began:
            print(f'}}')

    def emit_enum(self, ename_tup:typing.Tuple[str, str], values, emit_operators, rename:dict = None):
        ename = ename_tup[0]
        ecomm = ename_tup[1]
        if ecomm is not None:
            print(f'// {ecomm}')
        print(f'enum class {ename} : uint32_t {{')
        for enum_name, enum_value, enum_comment, _ in values:
            if rename and enum_name in rename:
                enum_name = rename[enum_name]
            if enum_comment is not None:
                print(f'    // {enum_comment}')
            if isinstance(enum_value, numbers.Number):
                print(f'    {enum_name} = 0x{enum_value:08x},')
            else:
                print(f'    {enum_name} = {enum_value},')
        print(f'}};')
        if emit_operators:
            print(f'constexpr inline {ename} operator |({ename} const a, {ename} const b) {{' +
                f' return ({ename})((uint32_t)a | (uint32_t)b); }}');
            print(f'constexpr inline {ename} operator &({ename} const a, {ename} const b) {{' +
                f' return ({ename})((uint32_t)a & (uint32_t)b); }}');

    def current_module(self, module:str):
        if self._current_module != module:
            if self._current_module != None:
                print(f'}} // hw::{self._current_module.lower()}')
            self._current_module = module
            print(f'namespace hw::{self._current_module.lower()} {{')

    def end_module(self):
        if self._current_module != None:
            print(f'}} // hw::{self._current_module.lower()}')


@dataclass(kw_only=True)
class EnumBuilder:
    re_mask = re.compile('.+_MASK$')
    re_offset = re.compile('.+_OFS$')

    _emitter : Emitter_C|None = None
    _modules : dict = field(default_factory=dict)
    _rename : dict = field(default_factory=dict)

    @dataclass
    class ModuleDesc:
        module:str
        module_re:re.Pattern
        regs:list

    @dataclass
    class RegisterEntry:
        module:str
        register:str
        group:typing.Optional[str]
        merge:typing.Optional[dict] = None # synthetic-enum-name : [ field-name, field-name, ... ]
        values:list = field(default_factory=list) # (trimmed-define, define, value, comment)

    @dataclass(kw_only=True)
    class BitmaskAnalyzer:
        _field_comment  = None
        _offset         = None
        _mask           = None
        _min            = None
        _max            = None
        _all_single_bit = None # merged analyzers only: True if every merged field is a 1-bit flag
        _values: list   = field(default_factory=lambda: []) # (short-enum-name, full-define, comment, num_value)
        # _numbers: list  = field(default_factory=lambda: [])

        # def __init__(self):
        #     super().__init__()
        #     pass

        def with_common(self):
            l = self._values.copy()
            if self._offset != None:
                l.append( ('offset', self._offset, None, self._offset) )
            if self._mask != None:
                l.append( ('mask', self._mask, None, self._mask) )
            if self._min != None:
                l.append( ('minimum', self._min, None, self._min) )
            if self._max != None:
                l.append( ('maximum', self._max, None, self._max) )
            return l

        def inject(self, field_name:str, field_def:str, full_define:str, value, comment):

            suffix = field_def.removeprefix(field_name).removeprefix('_')

            if suffix == 'OFS':
                self._offset = value if self._offset == None else min(self._offset, value)
            elif suffix == 'MASK':
                self._mask = value if self._mask == None else (self._mask | value)
                self._field_comment = comment
            elif suffix == 'MINIMUM' or suffix == "MNIMUM": # they have (had?) a typo
                self._min = value if self._min == None else min(self._min, value)
            elif suffix == 'MAXIMUM':
                self._max = value if self._max == None else max(self._max, value)
            else:
                self._values.append((suffix.lower(), full_define, comment, value))

        # merge incoming 'a' values (for now take only one value that is not zero) storing
        # it with the name of its field-name
        def merge(self, field_name, a:'EnumBuilder.BitmaskAnalyzer', merge_fields):
            def combine(mine, theirs, fn):
                if mine is None: return theirs
                if theirs is None: return mine
                return fn(mine, theirs)

            self._offset = combine(self._offset, a._offset, min)
            self._mask = combine(self._mask, a._mask, lambda x, y: x | y)
            self._min = combine(self._min, a._min, min)
            self._max = combine(self._max, a._max, max)

            single_bit = a.bit_count() == 1
            self._all_single_bit = single_bit if self._all_single_bit is None else (self._all_single_bit and single_bit)

            # for 1-bit flags drop the zero ('cleared') value, it means nothing in a combined bitmask;
            # multi-bit fields (e.g. an interrupt index or clock selector) keep all their values
            for value_id, full_define, comment, value in a._values:
                if single_bit and value == 0:
                    continue
                enum_id = f'{field_name.lower()}_{value_id}'
                self._values.append((enum_id, full_define, comment, value))


        def bit_count(self):
            if self._mask is None or self._offset is None: return 0
            m = self._mask >> self._offset
            return m.bit_length()

        def is_bitmask(self):
            mask_bits = self.bit_count()
            has_two_zeroes = sum(def_value == 0 for _, _, _, def_value in self._values) >= 2

            # print(f"// VALUES: {' '.join(f"{e}" for a,b,c,e in self._values)}")Vj
            # print(f"// values {len(self._values)} mask {self._mask:08x} offset {self._offset} mask_bits {mask_bits} hz {has_two_zeroes}\n")

            assert 'minimum' not in self._values
            assert 'offset' not in self._values
            assert 'mask' not in self._values

            if self.is_num(): return False
            if mask_bits == 1: return False
            if self._all_single_bit: return True # merged 1-bit flags
            if has_two_zeroes: return True
            
            return False

        def is_num(self): # True if field is a varying value (as opposed to and enum or a bit)
            return (self._min != None or self._max != None)

    def __init__(self, emitter):
        self._emitter = emitter
        self._modules = {}
        self._rename = {
            'long': 'long_',
            'auto': 'auto_',
            'true': 'true_',
            'false': 'false_',
            'unsigned': 'unsigned_',
            'static': 'static_',
            'signed': 'signed_'
        }

    def add_module(self, module:str, regs_array:list):
        mod_re=rf'^{module}_\S+$'
        md = EnumBuilder.ModuleDesc(module=module, module_re=re.compile(mod_re), regs=[])
        self._modules[module] = md
        for p in regs_array:
            reg = p[0]
            opts:dict | None = p[1] if len(p) > 1 else None
            grp = opts.get('group', None) if opts else None
            grp_re = (opts.get('group', '') + '_') if grp != None and grp[0] != '!' else ''
            rstr = f'(?P<mod>{module})_{grp_re}(?P<reg>{reg})_(?P<field>.+).*$'
            r = re.compile(rstr)
            md.regs.append((r, opts)) # register, opts

    # macro_tuple -> [value, comment]
    # d -> the macro symbol/definition itself
    def subdiv_define(self, db:dict, d:str, macro_tuple:typing.Tuple[str, str]):
        for mod,desc in self._modules.items():

            desc:EnumBuilder.ModuleDesc=desc
            if not desc.module_re.match(d):
                continue

            # if macro value does not start with an opening parethesis '(', it's not a definition
            # we're interested in. It may be something like a compatibility define that we're not gonna parse
            if not macro_tuple[0].startswith('(') and not str.isdigit(macro_tuple[0]):
                # print(f"Skipping {d}")
                continue

            for reg in desc.regs:
                pat : re.Pattern = reg[0]
                opts:dict = reg[1]

                if not (mat := pat.match(d)): continue
                m:re.Match = mat
                mod, reg, field = m.group('mod'), m.group('reg'), m.group('field')

                group = opts.get('group', None) if opts != None else None
                k = '_'.join((mod, group if group != None else '', reg))

                entry = db.get(k)
                if entry is None:
                    entry = EnumBuilder.RegisterEntry(
                        module=mod,
                        register=reg,
                        group=group,
                        merge=opts.get('merge', None) if opts else None)
                    db[k] = entry

                macro_value = parse_number(macro_tuple[0])
                comment = macro_tuple[1]
                entry.values.append((field, d, macro_value, comment))

    def process(self, defines:dict):

        # unique-key :: RegisterEntry
        db : typing.Dict[str, EnumBuilder.RegisterEntry] = {}

        # exam and group defines on component and register
        # dv is a tuple of (macro value, attached comment)
        for d,dv in defines.items():
            if d.startswith('_'): continue

            # print(f"define: {d} = {dv}", file=sys.stderr)
            # if d == 'VREF_CTL0_ENABLE0_OFS':
            #     print('break!', file=sys.stderr)
            self.subdiv_define(db, d, dv)

        # process each register that contains one or more fields
        for k,reg_info in db.items():
            values = reg_info.values # values of a register -> trimmed-define, define, value, comment
            merge_dict:dict|None = reg_info.merge # synthetic-enum-name : [ field-name, field-name, ... ]

            # field analyzers gathered per this register
            merged_analyzers = {} # merged-name :: analyzer
            analyzers = {} # field-name :: analyzer
            reg_name:str|None = reg_info.register

            # print(f"{k} :: {reg_info}")

            self._emitter.current_module(reg_info.module)

            # iterate over fields, as each field has its own OFS define
            field_names = [x[0].removesuffix('_OFS') for x in values if x[0].endswith('_OFS')]

            # a define belongs to the longest field name it starts with, so that e.g.
            # TXD_OUT_EN_ENABLE goes to field TXD_OUT_EN and not to field TXD_OUT
            def owner_of(define:str):
                return max((f for f in field_names if define.startswith(f + '_')), key=len, default=None)

            for field_name in field_names:

                field_related = [x for x in values if owner_of(x[0]) == field_name]
                bmask_analyzer = EnumBuilder.BitmaskAnalyzer()

                # iterate over 'field' values and stuff them into 'result' and set some variables
                for field_id in field_related:
                    # field_suffix, full_define, num_value, comment = field_def[0].removeprefix(field_name).removeprefix('_'), field_def[1], field_def[2], field_def[3]
                    bmask_analyzer.inject(field_name, *field_id)

                # search merge_dict values and if found, merge this enum-result into 'merged-enum'
                if merge_dict != None:
                    merged_name = None
                    merged_name = (key if not isinstance(values, str) and field_name in values else None for key, values in merge_dict.items())
                    merged_name = next((key for key in merged_name if key is not None), None)

                    if merged_name == None: # fallback to '*' which means to include any field into enum
                        for k,v in merge_dict.items():
                            if v == '*': merged_name = k

                    if merged_name != None:
                        manalyzer = merged_analyzers.setdefault(merged_name, EnumBuilder.BitmaskAnalyzer())
                        manalyzer.merge(field_name, bmask_analyzer, merge_dict[merged_name])
                        continue

                analyzers[field_name] = bmask_analyzer
            # end for field in fields

            # Output merged enums.
            # For now make a hack where if only merged fields are present, discard register namespace and put fields
            # directly into parent namespace (watch out for field groups!)
            if len(analyzers) == 0 and len(merged_analyzers) != 0:
                reg_name = None # nuke reg_name to None if no analyzers (only merged)
            self._emitter.begin_register(reg_name, reg_info.group)
            for field_name,analyz in itertools.chain(analyzers.items(), merged_analyzers.items()):
                values = analyz.with_common()
                self._emitter.emit_enum((field_name, analyz._field_comment), values, analyz.is_bitmask() and analyz.bit_count() > 1, self._rename)
            self._emitter.end_register()

        self._emitter.end_module()


def parse_file(filename):
    # Initialize Clang index
    index = clang.cindex.Index.create()

    # Parse the C file
    args=[
        '-I/Users/orl/Projects/mspm0/mspm0-sdk/source',
        '-I/Users/orl/Projects/mspm0/mspm0-sdk/source/third_party/CMSIS/Core/Include',
        '-D__MSPM0L1306__'
        ]
    translation_unit = index.parse(filename, args=args,
                                   options=clang.cindex.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD|clang.cindex.TranslationUnit.PARSE_INCLUDE_BRIEF_COMMENTS_IN_CODE_COMPLETION)

    defines={}
    file_lines={} # file-name :: lines[]

    def get_comment(loc:clang.cindex.SourceLocation):
        if not loc.file: return None
        if loc.file.name not in file_lines:
            with open(loc.file.name, 'r', encoding='utf-8') as file:
                lines = file.readlines()
                file_lines[loc.file.name] = lines
        else:
            lines = file_lines[loc.file.name]

        comment = None
        line_idx = loc.line-1
        l:str = lines[line_idx]
        if (idx := l.find('!<')) != -1:
            l = l[idx+2:]
            comment = ''
            while True:
                l = l.strip()
                if (comm_idx := l.rfind('*/')) != -1:
                    comment += l[:comm_idx].strip()
                    break
                else:
                    comment += l + ' '
                    line_idx = line_idx+1
                    l = lines[line_idx]

        return comment


    # Traverse the AST
    for cursor in translation_unit.cursor.walk_preorder():
        cursor: clang.cindex.Cursor = cursor
        # vv = "".join(f"{x.spelling}" for x in cursor.get_tokens())
        # vv = cursor.get_tokens()
        # print(f"CURSOR-TOKENS: {cursor.displayname} {cursor.kind} loc: {cursor.location} comment: {get_comment(cursor.location)}")

        # Macro definition
        if cursor.kind == clang.cindex.CursorKind.MACRO_DEFINITION:
            # if comment := cursor.raw_comment:
            #     print(f'raw_comment: {comment}')
            # if comment := cursor.brief_comment:
            #     print(f'brief_comment: {comment}')
            define_name = cursor.spelling
             # e:EvalResult = cursor.eval()
            # print(f"EVAL: {define_name} kind {e.kind()} {e} {e.as_unsigned()} ")
            tokens = list(cursor.get_tokens())
            # Concatenate the tokens to form the value of the macro
            define_value = ' '.join(tok.spelling for tok in tokens[1:])  # Skip the first token which is the name

            # print(f"token: {cursor.kind} --> {define_name} {tokens}")
            comment = get_comment(cursor.location)
            defines[define_name] = (define_value, comment)
        # if cursor.kind in (clang.cindex.CursorKind.MACRO_INSTANTIATION, 502):
        # print(f"CURSOR: {cursor.displayname} {cursor.kind} {cursor.data} comm: {cursor.raw_comment}")

    return defines

if __name__ == "__main__":
    clang.cindex.Config.set_library_path('/Library/Developer/CommandLineTools/usr/lib')
    # Path to the C file
    # filename = "/Users/orl/Projects/mspm0-sdk/source/ti/devices/msp/peripherals/hw_gptimer.h"
    filename = "/Users/orl/Projects/mspm0/mspm0-sdk/source/ti/devices/msp/msp.h"
    # print("cwd: " + os.path.abspath(os.path.curdir))
    # filename = "gener/test.h"

    funs = [
        ("clang_Cursor_Evaluate",
         [clang.cindex.Cursor],
         clang.cindex.c_object_p),

        ("clang_EvalResult_dispose",
         [clang.cindex.c_object_p]),

        ("clang_EvalResult_getAsUnsigned",
         [EvalResult],
         c_uint),

        ("clang_EvalResult_getKind",
         [EvalResult],
         c_int),
    ]

    def cursor_eval(self):
        return EvalResult(clang.cindex.conf.lib.clang_Cursor_Evaluate(self))

    clang.cindex.Cursor.eval = cursor_eval

    for f in funs:
        clang.cindex.register_function(clang.cindex.conf.lib, f, not clang.cindex.conf.compatibility_check)

    # for k in clang.cindex.CursorKind.get_all_kinds():
    #     print(k)

    defines = parse_file(filename)

    int_event_x = lambda grp, merge = None : [
        ('IIDX',    { 'group':grp, 'acc':'rw', 'merge': {'IIDX': '*'} }),
        ('IMASK',   { 'group':grp, 'acc':'rw', 'merge': {'IMASK': '*'} } ),
        ('RIS',     { 'group':grp, 'acc':'r', 'merge': {'RIS': '*'} } ),
        ('MIS',     { 'group':grp, 'acc':'r', 'merge': {'MIS': '*'} } ),
        ('ISET',    { 'group':grp, 'acc':'w', 'merge': {'ISET': '*'} } ),
        ('ICLR',    { 'group':grp, 'acc':'w', 'merge': {'ICLR': '*'} } ),
    ]

    sub_pub_x = lambda scnt, pcnt : \
        [ (f'FSUB_{n}', ) for n in range(0,scnt)] + \
        [ (f'FPUB_{n}', ) for n in range(0,pcnt)]

    desc_evt_dbg = lambda has_pdbg, has_desc=True : [
        *([('PDBGCTL', )] if has_pdbg else []),
        ('EVT_MODE', ),
        ('DESC', ) ]

    gprcm_x = lambda has_clk, stat_in_gprcm = False : [
        ('PWREN', { 'group':None, } ),
        ('RSTCTL', { 'group':None, } ),
        *([('CLKCFG', { 'group':None, } )] if has_clk else []),
        ('STAT', { 'group':'GPRCM' if stat_in_gprcm else None, } ) ]


    gptimer_pat = [
        ('CLKDIV', ),
        ('CLKSEL', { 'merge': { 'CLOCK_SEL': ['LFCLK_SEL', 'MFCLK_SEL', 'BUSCLK_SEL', 'BUS2XCLK_SEL']}  } ),

        ('CCPD', ),
        ('ODIS', ),
        ('CCLKCTL', ),
        ('CPS', ),
        ('CPSV', ),
        ('CTTRIGCTL', ),
        ('CTTRIG', ),
        ('FSCTL', ),
        ('GCTL', ),
        ('CTR', ),
        ('CTRCTL', ),
        ('LOAD', ),
        ('CC_01', ),
        ('CC_23', ),
        ('CCCTL_01', ),
        ('CCCTL_23', ),
        ('CCCTL_45', ),
        ('OCTL_01', ),
        ('OCTL_23', ),
        ('CCACT_01', ),
        ('CCACT_23', ),
        ('IFCTL_01', ),
        ('IFCTL_23', ),
        ('PL', ),
        ('DBCTL', ),
        ('TSEL', ),
        ('RC', ),
        ('RCLD', ),
        ('QDIR', ),
        ('FCTL', ),
        ('FIFCTL', ),
    ] + int_event_x('CPU_INT', {'ICLR': '*'} ) \
      + int_event_x('GEN_EVENT0', {'FL': '*'} ) \
      + int_event_x('GEN_EVENT1', {'FL': '*'} ) \
      + sub_pub_x(2, 2) \
      + desc_evt_dbg(True) \
      + gprcm_x(has_clk=False, stat_in_gprcm=False)

    # iomux_pins = [(f'PINCM{n}', ) for n in range(1, 28+1)]
    iomux_pat = [
        ('PINCM', ),
    ]

    gpio_dio0_15 = [f'DIO{n}' for n in range(0,16)]
    gpio_dio16_31 = [f'DIO{n}' for n in range(16,32)]
    gpio_dio = gpio_dio0_15 + gpio_dio16_31
    gpio_din = [f'DIN{n}' for n in range(0,32)]
    gpio_dout = [f'DOUT{n}' for n in range(0,32)]
    gpio_pat = [
        ('CLKOVR', ),

        ('DOUT3_0', ),
        ('DOUT7_4', ),
        ('DOUT11_8', ),
        ('DOUT15_12', ),
        ('DOUT19_16', ),
        ('DOUT23_20', ),
        ('DOUT27_24', ),
        ('DOUT31_28', ),

        ('DOUT31_0', { 'merge': { 'DOUT' : gpio_dio } }),
        ('DOUTSET31_0', { 'merge': { 'DOUTSET' : gpio_dio } }),
        ('DOUTCLR31_0', { 'merge': { 'DOUTCLR' : gpio_dio } }),
        ('DOUTTGL31_0', { 'merge': { 'DOUTTGL' : gpio_dio } }),

        ('DOE31_0', { 'merge': { 'DOE' : gpio_dio } }),
        ('DOESET31_0', { 'merge': { 'DOESET' : gpio_dio } }),
        ('DOECLR31_0', { 'merge': { 'DOECLR' : gpio_dio } }),

        ('DIN3_0', ),
        ('DIN7_4', ),
        ('DIN11_8', ),
        ('DIN15_12', ),
        ('DIN19_16', ),
        ('DIN23_20', ),
        ('DIN27_24', ),
        ('DIN31_28', ),
        ('DIN31_0', { 'merge': { 'DIN' : gpio_dio } }),

        ('POLARITY15_0', { 'merge': { 'POLARITY15_0' : gpio_dio } }),
        ('POLARITY31_16', { 'merge': { 'POLARITY31_16' : gpio_dio } }),
        ('CTL', ),
        ('FASTWAKE', { 'merge': { 'FASTWAKE' : gpio_din } }),
        ('SUB0CFG', ),
        ('FILTEREN15_0', { 'merge': { 'FILTEREN15_0' : gpio_din } }),
        ('FILTEREN31_16', { 'merge': { 'FILTEREN31_16' : gpio_din } }),
        ('DMAMASK', { 'merge': { 'DMA_MASK' : gpio_dout } }),
        ('SUB1CFG', ),
    ] + int_event_x('CPU_INT', {'DIO': gpio_dio} ) \
      + int_event_x('GEN_EVENT0', {'DIO': gpio_dio0_15}) \
      + int_event_x('GEN_EVENT1', {'DIO': gpio_dio16_31}) \
      + sub_pub_x(2, 2) \
      + desc_evt_dbg(True) \
      + gprcm_x(has_clk=False, stat_in_gprcm=False)

    dma_event_merge = {
        'DMACH': [f'DMACH{n}' for n in range(0,16)],
        'PREIRQCH': [f'PREIRQCH{n}' for n in range(0,8)],
        }
    dma_pat = [
        ('DMAPRIO', ),
        ('DMATCTL', ),
        ('DMACTL', ),
        ('DMASA', ),
        ('DMADA', ),
        ('DMASZ', ),
    ] + int_event_x('CPU_INT', dma_event_merge) \
      + int_event_x('GEN_EVENT', dma_event_merge) \
      + sub_pub_x(2, 1) \
      + desc_evt_dbg(True)

    debugss_pat = [
        ('TXD', ),
        ('TXCTL', ),
        ('RXD', ),
        ('RXCTL', ),
        ('SPECIAL_AUTH', { 'merge': { 'SPECIAL_AUTH': '*' }} ),
        ('APP_AUTH', { 'merge': { 'APP_AUTH': '*' }} ),
    ] + int_event_x(None, None) \
      + desc_evt_dbg(False)

    cpuss_pat = [
        ('CTL', { 'merge': { 'CTL':'*' } }),
    ] + int_event_x('INT_GROUP', None) \
      + desc_evt_dbg(False)

    comp_pat = [
        ('CTL0', ),
        ('CTL1', ),
        ('CTL2', ),
        ('CTL3', ),
        ('STAT', ),
    ] + gprcm_x(has_clk=True, stat_in_gprcm=True) \
      + sub_pub_x(2, 1) \
      + desc_evt_dbg(has_pdbg=False, has_desc=True) \
      + int_event_x('CPU_INT', None) \
      + int_event_x('GEN_EVENT', None)

    adc12_pat = [
        ('CTL0', ),
        ('CTL1', ),
        ('CTL2', ),
        ('CTL3', ),
        ('CLKFREQ', ),
        ('SCOMP0', ),
        ('SCOMP1', ),
        ('WCLOW', ),
        ('WCHIGH', ),
        ('FIFODATA', ),
        ('MEMCTL', ),
        ('MEMRES', ),
        ('STATUS',  { 'merge': { 'STATUS': '*' } } ),
    ] + gprcm_x(has_clk=True, stat_in_gprcm=False) \
      + sub_pub_x(1, 1) \
      + desc_evt_dbg(has_pdbg=False) \
      + int_event_x('CPU_INT', None) \
      + int_event_x('GEN_EVENT', None) \
      + int_event_x('DMA_TRIG', None)

    vref_pat = [
        ('CLKDIV', ),
        ('CLKSEL', ),
        ('CTL0', ),
        ('CTL1', ),
        ('CTL2', ),
    ] + gprcm_x(has_clk=False, stat_in_gprcm=False)

    oa_pat = [
        ('CLKOVR', ),
        ('PWRCTL', ),
        ('CTL', ),
        ('CFG', ),
        ('STAT', ),
    ] + gprcm_x(has_clk=False, stat_in_gprcm=True)

    sysctl_pat = [
        ('NMIIIDX', ),
        ('NMIRIS', ),
        ('NMIISET', ),
        ('NMIICLR', ),
        ('SYSOSCCFG', ),
        ('MCLKCFG', ),
        ('GENCLKCFG', ),
        ('GENCLKEN', ),
        ('PMODECFG', ),
        ('FCC', ),
        ('RESETCMD', ),
        ('BORTHRESHOLD', ),
        ('BORCLRCMD', ),
        ('SYSOSCFCLCTL', ),
        ('SHDNIOREL', ),
        ('EXRSTPIN', ),
        ('CLKSTATUS', ),
        ('SYSSTATUS', ),
        ('RSTCAUSE', ),
        ('RESETLEVEL', ),
        ('PMUOPAMP', ),
        ('SHUTDNSTORE0', ),
        ('SHUTDNSTORE1', ),
        ('SHUTDNSTORE2', ),
        ('SHUTDNSTORE3', ),
        ('SYSSTATUSCLR', ),
        ('SWDCFG', ),
        ('SYSOSCTRIMUSER', ),
        ('SRAMBOUNDARY', ),
        ('SYSTEMCFG', ),
        ('WRITELOCK', ),
        ('FCCCMD', ),
    ]  + int_event_x('SYSCTL_INT', None)

    uart_pat = [
        ('CLKDIV', ),
        ('CLKSEL', { 'merge': { 'CLKSEL': '*' } }),
        ('INTCTL', ),
        ('CTL0', ),
        ('LCRH', ),
        ('STAT', { 'merge': { 'STAT': '*' } }),
        ('IFLS', ),
        ('IBRD', ),
        ('FBRD', ),
        ('GFCTL', ),
        ('TXDATA', ),
        ('RXDATA', ),
        ('LINCNT', ),
        ('LINCTL', ),
        ('LINC0', ),
        ('LINC1', ),
        ('IRCTL', ),
        ('AMASK', ),
        ('ADDR', ),
        ('CLKDIV2', )
    ] + gprcm_x(has_clk=True, stat_in_gprcm=True) \
      + desc_evt_dbg(has_pdbg=True,has_desc=False) \
      + int_event_x('CPU_INT' ) \
      + int_event_x('DMA_TRIG_RX' ) \
      + int_event_x('DMA_TRIG_TX' )


    emit = Emitter_C()
    emit.do_prefix()
    build:EnumBuilder = EnumBuilder(emit)
    build.add_module('GPTIMER', gptimer_pat)
    build.add_module('GPIO', gpio_pat)
    build.add_module('IOMUX', iomux_pat)
    build.add_module('DMA', dma_pat)
    build.add_module('DEBUGSS', debugss_pat)
    build.add_module('CPUSS', cpuss_pat)
    build.add_module('COMP', comp_pat)
    build.add_module('ADC12', adc12_pat)
    build.add_module('VREF', vref_pat)
    build.add_module('OA', oa_pat)
    build.add_module('SYSCTL', sysctl_pat)
    build.add_module('UART', uart_pat)

    build.process(defines)

    emit.do_suffix()