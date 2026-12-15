#!/usr/bin/env python
"""
A script that uses the SwarmUI API to generate images based on
parameters taken from a mix of command-line options, canned
modifications, JSON files, and metadata from previous
SwarmUI-generated images.
"""

import io
import os
import sys
import base64
import configparser
import json
import gzip
import exiftool
import click
import requests
from requests.exceptions import HTTPError
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from PIL import ImageFilter
import math
import re
import importlib.resources
from string import Template
from datetime import datetime

invalid_params = [
    'swarm_version',
    'rounding',
    'fix_resolution',
    'host',
    'proto',
    'port'
]
array_params = [
    'loras',
    'loraweights',
    'loratencweights',
    'lorasectionconfinement'
]
preset_exclude_params = [
    'images',
    'seed',
    'variationseed',
    'wildcardseed',
    'prompt',
    'negativeprompt',
    'seedvrimagefile',
    'batchsize',
    'imageformat',
    'donotsave'
]

# canned sets of parameters; override by creating ~/.sui
# 
default_rules = """
# 'rounding' field is used internally to calculate the resolutions
# for aspect ratios (most models prefer resolutions where X and Y
# are divisible by 64), and is not passed to SwarmUI.
# 'fix_resolution' field is used internally to round up the requested
# resolution to /64 and then crop it after image generation.
#
#[DEFAULT]
#host = remoteswarm.example.com
#port = 9999
#
[sdxl]
model=sd_xl_base_1.0
cfgscale=6.5
steps=36
sidelength=1024
rounding=64
sampler=dpmpp_2m_sde_gpu
scheduler=beta

[zit]
model = z_image_turbo_bf16
steps= 9
cfgscale = 1.0
sidelength=1024
rounding=64
sampler = euler_ancestral
scheduler = simple
sigmashift = 3.0
fix_resolution = true

[512]
sidelength=512
rounding=16

[768]
sidelength=768
rounding=16

[2k]
sidelength=1472
rounding=64

[2x]
refinercontrolpercentage = 0.4
refinermethod = PostApply
refinerupscale = 2.0
# recommended: model-4xNomosUniDAT_bokeh_jpg_-_v2-0
refinerupscalemethod = pixel-lanczos
refinersampler = seeds_2
refinerscheduler = kl_optimal
refinerdotiling = true

[vary15]
variationseed = -1
variationseedstrength = 0.15
"""

class stealth:
    """
    Parse SwarmUI stealth metadata from PNG/WEBP files in either RGB
    or alpha channels, and write it out as WEBP+alpha (the only sensible
    combination).
    """

    @staticmethod
    def _decode_alpha(image, start=0, count=1):
        """
        Convert the low bit of each pixel in the alpha channel into bytes,
        where pixel (x,y) through (x,y+7) contain the bits in order, high
        to low.
        """
        start *= 8
        count *= 8
        lowbits = list()
        h = image.height
        x = start // h
        y = start % h
        while len(lowbits) < count:
            a = image.getpixel((x, y))[3]
            lowbits.append(a&1)
            y += 1
            if y == h:
                y = 0
                x += 1
        buf = bytearray()
        for i in range(0, len(lowbits), 8):
            b = 0
            for j in range(8):
                if i + j < len(lowbits):
                    b |= lowbits[i + j] << (7 - j)
            buf.append(b)
        return buf

    @staticmethod
    def _decode_rgb(image, start=0, count=1):
        """
        Convert the low bit of each channel in each pixel into bytes,
        where pixel (x,y) through (x,y+2) contain the bits in order, high
        to low, with one leftover to start the next byte. Because this
        is a pain in the ass to decode at arbitrary offsets, it's easier
        to just start from 0 each time and discard the unused bytes.
        """
        count *= 8
        lowbits = list()
        h = image.height
        x = 0
        y = 0
        while len(lowbits) < start * 8 + count:
            r,g,b = image.getpixel((x, y))
            lowbits.append(r&1)
            lowbits.append(g&1)
            lowbits.append(b&1)
            y += 1
            if y == h:
                y = 0
                x += 1
        buf = bytearray()
        # discard leftover bits
        while len(lowbits) % 8:
            lowbits.pop()
        for i in range(0, len(lowbits), 8):
            b = 0
            for j in range(8):
                if i + j < len(lowbits):
                    b |= lowbits[i + j] << (7 - j)
            buf.append(b)
        if start > 0:
            return buf[start:]
        return buf


    @staticmethod
    def _decode(image, start=0, count=1):
        if image.mode == 'RGBA':
            return stealth._decode_alpha(image, start, count)
        else:
            return stealth._decode_rgb(image, start, count)


    @staticmethod
    def load(file):
        """
        Check the low bits of a WEBP/PNG image to see if it contains
        a JSON metadata structure:
            00-07   "stealth_"
            08-0A   "png" or "rgb" (stored in alpha channel or RGB)
            0B-0E   "comp" or "info" (gzipped or raw)
            0F-12   32-bit big-endian integer length of data, IN BITS
            13-??   data bytes
        If the image has an alpha channel, the low bits of pixels (0,0)
        through (0,7) contain the first byte; otherwise, the low bits
        of each of the RGB channels in pixels (0,0) through (0,2) contain
        the first byte (RGBRGBRG) as well as the high bit of the second
        byte.
        """
        try:
            im = Image.open(file)
        except Exception as e:
            print(e)
            sys.exit()
        if im.format in ['WEBP', 'PNG']:
            magic = stealth._decode(im, 0, 11).decode(errors='ignore')
            if magic in ['stealth_png', 'stealth_rgb']:
                is_comp = stealth._decode(im, 11, 4).decode(errors='ignore')
                data_len = 0
                for b in stealth._decode(im, 15, 4):
                    data_len = data_len * 256 + b
                data = stealth._decode(im, 19, data_len//8)
                if is_comp == 'comp':
                    data = gzip.decompress(data)
                params = data.decode(errors='ignore')
                return params
        return None

    @staticmethod
    def save(image, outfile, meta):
        im = image.convert('RGBA')
        payload = gzip.compress(bytes(meta, encoding='utf-8'))
        paylen = int.to_bytes(len(payload) * 8, length=4, byteorder='big',
            signed=False)
        magic = bytes('stealth_pngcomp', encoding='utf-8')
        data = magic + paylen + payload
        alphabits = list()
        for byte in data:
            for i in format(byte, '08b'):
                alphabits.append(int(i)+254)
        offset = 0
        for x in range(im.width):
            for y in range(im.height):
                r,g,b,a = im.getpixel((x,y))
                if offset < len(alphabits):
                    im.putpixel((x,y), (r, g, b, alphabits[offset]))
                    offset += 1
                else:
                    break
            if offset >= len(alphabits):
                break
        try:
            im.save(outfile, 'WEBP', quality=80, method=6)
        except Exception as e:
            raise click.ClickException(f"{outfile}: {e}")


class swarmui:
    """simple API wrapper for SwarmUI"""
    def __init__(self, *, proto = '', host = '', port = ''):
        self._headers = {
            'user-agent': 'sui/1.0.0',
            'Content-Type': 'application/json',
            'Accept': 'application/json'
        }
        self._config = configparser.RawConfigParser()
        config_file = os.path.join(os.path.expanduser("~"), ".sui")
        if os.path.isfile(config_file):
            self._config.read(config_file)
        else:
            self._config.read_string(default_rules)
        if proto:
            self._proto = proto
        elif self._config.has_option('DEFAULT', 'proto'):
            self._proto = self._config.get('DEFAULT', proto)
        else:
            self._proto = 'http'
        if host:
            self._host = host
        elif self._config.has_option('DEFAULT', 'host'):
            self._host = self._config.get('DEFAULT', 'host')
        else:
            self._host = 'localhost'
        if port:
            self._port = port
        elif self._config.has_option('DEFAULT', 'port'):
            self._port = self._config.get('DEFAULT', 'port')
        else:
            self._port = '7801'

    @property
    def baseurl(self):
        return f"{self.proto}://{self.host}:{self.port}"
    @property
    def proto(self):
        return self._proto
    @proto.setter
    def proto(self, value):
        self._proto = value
    @property
    def host(self):
        return self._host
    @host.setter
    def host(self, value):
        self._host = value
    @property
    def port(self):
        return self._port
    @port.setter
    def port(self, value):
        self._port = value

    def create_session(self):
        response = self._post("/API/GetNewSession", params={})
        self._change_usersettings(session=response['session_id'])
        return response['session_id']

    def generate_image(self, params:dict, *, outfile="sui-output.png",
        session:str):
        params['session_id'] = session
        params['images'] = 1
        if 'imageformat' not in params:
            params['imageformat'] = 'PNG'
        if 'save_on_server' not in self.params:
            params['donotsave'] = True
        # strip invalid params that generate warnings in logfiles
        for noise in invalid_params:
            if noise in params:
                del params[noise]
        for fixup in array_params:
            if fixup in params:
                _array2str(params, fixup)
        response = self._post("/API/GenerateText2Image", params=params,
            timeout=3600)
        imagefile = response['images'][0]
        source = ""
        if 'personalnote' in params:
            notes = params['personalnote'].split(';')
            for note in notes:
                key, val = note.split(':')
                if key == 'source':
                    source = val
        self._download_image(imagefile, outfile, source)
        return(outfile)

    def list_rules(self):
        return self._config.sections()

    def get_rule_params(self, rule:str):
        if self._config.has_section(rule):
            items = dict(self._config.items(section=rule))
            return items
        print(f"Warning: config file has no rule '{rule}'")
        return dict()

    def merge_params(self, sets:list):
        """merge multiple sets of parameters into one, keeping the last version of each key"""
        params = dict()
        for s in sets:
            for item in s:
                if s[item] == 'unset' and item in params:
                    del params[item]
                else:
                    params[item] = s[item]
        return params

    def get_models(self, *, type='Stable-Diffusion'):
        """retrieve the names of available models (base, lora, vae)"""
        params = {
            "session_id": self.session_id,
            "path": "",
            "depth": 4,
            "subtype": type # Stable-Diffusion, LoRA, VAE
        }
        response = self._post("/API/ListModels", params=params)
        return response['files']

    def get_luts(self):
        """retrieve the names of PostRender extension LUTS"""
        luts = dict()
        response = self._post("/API/ListT2IParams",
            params={'session_id': self.session_id})
        for param in response['list']:
            if param['id'] == 'lutname':
                luts = param['values']
        return luts

    def get_server_params(self):
        """retrieve all user-visible T2I parameters"""
        params = list()
        response = self._post("/API/ListT2IParams",
            params={'session_id': self.session_id})
        for param in response['list']:
            if 'visible' in param and param['visible']:
                params.append(param)
        return params

    def create_preset(self, name:str, params:dict):
        """Create a new preset on the server containing the supplied params"""
        response = self._post("/API/AddNewPreset", params={
            'session_id': self.session_id,
            'title': name,
            'description': 'created by sui.py from image metadata',
            'param_map': params,
            'is_edit': False
        })
        if 'preset_fail' in response:
            raise click.ClickException(f"{name}: {response['preset_fail']}")

    def _get(self, call:str, *, timeout=30):
        """Send GET request to a SwarmUI endpoint"""
        url = f"{self.baseurl}{call}"
        try:
            response = requests.get(url, timeout=timeout)
            response.raise_for_status()
        except requests.exceptions.RequestException as err:
            raise SystemExit(err)
        return response

    def _post(self, call:str, *, params:dict, timeout=5):
        """Send POST request with JSON parameters to a SwarmUI endpoint"""
        url = f"{self.baseurl}{call}"
        try:
            response = requests.post(url, json=params, headers=self._headers,
                timeout=timeout)
            response.raise_for_status()
        except requests.exceptions.RequestException as err:
            raise SystemExit(err)
        if 'error' in response.json():
            print(f"{call} failed: {response.json()['error']}")
        return response.json()

    # Warning: this API call always returns success; you *must* check
    # the server logs for failures.
    def _change_usersettings(self, *, session:str):
        """force specific filename format, as PNG, with metadata"""
        params = {
            'session_id': session,
            'settings': {
                'fileformat.reformattransientimages': True,
                'fileformat.savemetadata': True
            }
        }
        response = self._post("/API/ChangeUserSettings", params=params)

    def _download_image(self, imagefile:str, outputfile:str, source:str):
        """download generated image from SwarmUI server"""
        if 'base64' in imagefile:
            b64 = imagefile.split(',')[1]
            img = base64.b64decode(b64)
            img_stream = io.BytesIO(img)
        else:
            img_stream = io.BytesIO()
            response = self._get(f"/{imagefile}")
            for chunk in response.iter_content(chunk_size=16*1024):
                img_stream.write(chunk)
        output = Image.open(img_stream)

        ops = dict()
        meta = output.info
        if 'parameters' in meta:
            ops['meta'] = meta['parameters']
        if 'webp_output' in self.params and self.params['webp_output']:
            ops['webp'] = True
        elif 'jpeg_output' in self.params and self.params['jpeg_output']:
            if 'jpeg_quality' in self.params:
                ops['jpg'] = self.params['jpeg_output']
            else:
                ops['jpg'] = True
        if self.crop:
            ops['crop'] = self.crop
        if self.unsharp_mask:
            ops['unsharp'] = {'r': self.um_r, 'p': self.um_p, 't': self.um_t}
        ops['save'] = outputfile
        if source:
            ops['source'] = source # DocumentName
        process(ops).apply(output)


class process:
    """
    collect all client-side post-processing operations: crop,
    unsharp-mask, resize, jpeg&webp conversion, unsharp masking,
    and metadata storage (including stealth metadata).
    """
    def __init__(self, ops:dict):
        self._op = dict()
        if ops:
            for k in ops:
                self._op[k] = ops[k]
        # each op is a dict
        # order of operations:
        #   op=crop (val=bbox; used by fix_resolution, can be different
        #           for each image)
        #   op=longside (val=resize long side of image to)
        #   op=shortside (val=resize short side of image to)
        #   op=size (val=percentage (<100))
        #   op=sharp (val={'r': radius, 'p': percent, 't': threshold})
        #   op=jpg (val=quality (<100))
        #   op=webp (val=true/false; save as webp with meta in alpha channel)
        #       webp overrides jpg
        #   op=source (val=original image being re-genned)
        #   op=meta (val=metadata_dict; used by save op)
        #   op=save (val=filename)
    @property
    def op(self):
        """list of operations to process for an image"""
        return self._op
    @op.setter
    def op(self, value):
        for k,v in value:
            self._op[k] = v
        return self._op

    def delete(self, op):
        if op in self._op:
            del self._op[op]

    def apply(self, image:Image):
        """return an Image object with all operations applied in sequence"""
        op = self.op
        if 'meta' in op:
            image_meta = op['meta']
        else:
            image_meta = None
        if 'crop' in op:
            image = image.crop(op['crop'])
        if 'longside' in op:
            if image.width > image.height:
                scale = op['longside'] / image.width
            else:
                scale = op['longside'] / image.height
            op['size'] = 100 * scale
        if 'shortside' in op:
            if image.width < image.height:
                scale = op['shortside'] / image.width
            else:
                scale = op['shortside'] / image.height
            op['size'] = 100 * scale
        if 'size' in op:
            size = op['size']
            if size < 100:
                image = image.resize((round(image.width * size/100),
                    round(image.height * size/100)))
        if 'retro' in op:
            grid, palette = op['retro']
            if image.mode == 'RGBA':
                image = image.convert('RGB')
            downsampled = image.resize((image.width // grid, image.height // grid),
                Image.Resampling.LANCZOS)
            quantized = downsampled.quantize(colors=palette,
                method=Image.Quantize.MAXCOVERAGE)
            pixelated = quantized.resize((image.width, image.height),
                Image.Resampling.NEAREST)
            if pixelated.mode == 'P':
                pixelated = pixelated.convert('RGB')
            image = pixelated

        if 'sharp' in op:
            image = image.filter(ImageFilter.UnsharpMask(
                radius=float(op['sharp']['r']), percent=int(op['sharp']['p']),
                threshold=int(op['sharp']['t'])))
        # TODO: collapse these two into 'save' so it picks up the exif
        # data and saves only once
        if 'webp' in op and op['webp']:
            stealth.save(image, op['save'], image_meta)
            del op['save']
        elif 'jpg' in op and op['jpg']:
            jpg_quality = 85
            if type(op['jpg']) is int and op['jpg'] < 100 and op['jpg'] > 0:
                jpg_quality = op['jpg']
            # in-memory conversion
            f = io.BytesIO()
            if image.mode == 'RGBA':
                image = image.convert('RGB')
            image.save(f, 'JPEG', optimize=True, quality=jpg_quality,
                progressive=True)
            f.seek(0)
            image = Image.open(f)
        if 'save' in op:
            exif = image.getexif()
            if 'source' in op:
                exif[269] = op['source']
            if image.format == 'JPEG':
                try:
                    image.save(op['save'], exif=exif)
                except Exception as e:
                    raise click.ClickException(f"{op['save']}: {e}")
                exiftool.ExifToolHelper().set_tags(op['save'],
                    {'EXIF:UserComment': json.dumps(json.loads(image_meta))},
                    params=['-overwrite_original', '-preserve'])
            # crop() and resize() clear image.format, sigh
            elif image.format == 'PNG' or image.format is None:
                if image.mode == 'RGBA':
                    image = image.convert('RGB')
                png_meta = PngInfo()
                png_meta.add_text('parameters', image_meta)
                try:
                    image.save(op['save'], exif=exif, pnginfo=png_meta)
                except Exception as e:
                    raise click.ClickException(f"{op['save']}: {e}")
        return image

    def as_json(self):
        return json.dumps(self.op)


def get_file_params(file:str, verbose=False):
    """load image params from either a JSON file or image metadata"""
    base, ext = os.path.splitext(file)
    if ext.lower() == '.json':
        with open(file, "r") as jfile:
            return json.load(jfile)
    elif ext.lower() in ['.png', '.jpg', '.jpeg', '.webp']:
        with Image.open(file) as image:
            metadata = image.info
            params = dict()
            if image.format == 'PNG':
                if 'parameters' in metadata:
                    p = metadata["parameters"]
                    if j := json.loads(p):
                        if sui := j["sui_image_params"]:
                            params = sui
                        if verbose:
                            params = j
                elif 'prompt' in metadata:
                    # fallback to ComfyUI workflow
                    p = metadata["prompt"]
                    params = json.loads(p)
            elif image.format == 'JPEG':
                metadata = exiftool.ExifToolHelper().get_metadata(file)[0]
                if 'EXIF:UserComment' in metadata:
                    if j := json.loads(metadata['EXIF:UserComment']):
                        if sui := j["sui_image_params"]:
                            params = sui
                        if verbose:
                            params = j
            elif image.format == 'WEBP':
                metadata = stealth.load(file)
                if metadata and metadata != '{}':
                    j = json.loads(metadata)
                    if sui := j["sui_image_params"]:
                        params = sui
                    if verbose:
                        params = j
            else:
                print(f"{file}: no SwarmUI metadata found")
        return params
    else:
        print(f"{file}: unknown file type")

# swarmui request format is slightly different from returned metadata
# 
def _array2str(d:dict, k:str):
    """convert d[k] from list to comma-separated string"""
    if type(d[k]) is list:
        d[k] = ','.join(d[k])
def _str2array(d:dict, k:str):
    """convert d[k] from comma-separated string to list"""
    if type(d[k]) is str:
        d[k] = d[k].split(',')


@click.group()
@click.option('-P', '--proto', default='http',
    help='protocol (http/https)')
@click.option('-h', '--host', default='',
    help='server name or IP address')
@click.option('-p', '--port', default='',
    help='port server is listening on')
@click.option('-a', '--aspect', type=str,
    help='aspect ratio as X:Y or as specific XxY pixel resolution')
@click.option('-s', '--sidelength', type=str,
    help='model sidelength as pixels/divisor (default 1024/64)')
@click.option('-f', '--fix-resolution', is_flag=True,
    help='''
        round XxY resolution up to nearest /64, then crop after generating;
        this avoids visual artifacts at image edges for certain models
    ''')
@click.option('-j', '--jpeg-output', is_flag=True,
    help='''
        tell SwarmUI to generate JPG output instead of PNG. This is
        done after any other client-side modifications such as
        --fix-resolution and --unsharp.
    ''')
@click.option('-J', '--jpeg-quality', type=int,
    help='JPEG conversion quality (default 85)')
@click.option('-w', '--webp-output', is_flag=True,
    help='''
        tell SwarmUI to generate WEBP output instead of PNG. This is
        done after any other client-side modifications such as
        --fix-resolution and --unsharp. Metadata will be stored with
        the "stealth" method, in the low bits of the alpha channel.
        Lossy quality is fixed at 85.
    ''')
@click.option('-t', '--template', default='$pre-$set-$seq.$ext',
    help="""
        filename template for generated images (default "$pre-$set-$seq.$ext").
        The following variables are available: pre, set, seq, ext, ymd, hms.
        A template without a $seq variable will generate a fixed filename,
        overwriting it if it already exists.
    """)
@click.option('--pre', default='genai',
    help='template variable "pre"')
@click.option('--set', default='img',
    help='template variable "set"')
@click.option('--seq', default=1,
    help='template variable "seq" initial value (auto-increments)')
@click.option('--pad', default=4,
    help='zero-padding length for "seq" (default 4)')
def cli(proto, host, port, aspect, sidelength, pre, set, seq, pad, template,
    fix_resolution, jpeg_output, jpeg_quality, webp_output):
    # TODO: process global options here to simplify subcommands;
    # just put them in a convenient global dict
    pass


@cli.command()
@click.option('-m', '--model', type=str,
    help='''
        Case-insensitive unique substring of base model name to render
        images with (use list-models to see what's available on the
        server).
    ''')
@click.option('-l', '--loras', type=str, multiple=True,
    help='''
        Case-insensitive unique substring of LoRA model name to enable
        for rendering. Append ":0.x" to set strength < 1; you can also
        add a second option ":base" or ":refine" to restrict the LoRA
        to that part of the render (e.g. "zelda:0.8:base").
    ''')
@click.option('-r', '--rules', multiple=True,
    help='config-file parameter set (overrides file params)')
@click.option('-p', '--params', multiple=True,
    help='''
        comma-separated list of SwarmUI parameters and values as p=v
        (overrides file params and rules)
    ''')
@click.option('-s', '--save-on-server', is_flag=True,
    help='''
        tell SwarmUI to save the generated images; by default,
        only the downloaded copy will exist.
    ''')
@click.option('-n', '--dry-run', is_flag=True,
    help='just print the arguments that would be used to generate images')
@click.option('-L', '--lut-name', type=str,
    help='''
        Case-insensitive unique substring identifying a LUT to apply
        after rendering; this requires the SwarmUI PostRender
        extension and some .cube files in Models/lut. It can be
        applied at reduced strength by adding ":0.x", as with LoRAs.
        Use list-luts to see what's available.
    ''')
@click.option('-u', '--unsharp-mask', is_flag=True,
    help='apply unsharp mask to images before saving')
@click.option('-U', '--unsharp-params', default='0.65/65/5',
    help='''
        unsharp mask parameters as radius/percentage/threshold
        (default "0.65/65/5").
    ''')
@click.option('-c', '--count-stdin', default=1,
    help='number of incoming lines on STDIN; used only by the progress bar.')
@click.argument('sources', nargs=-1)
@click.pass_context
def gen(ctx, model, loras, params, rules, sources, dry_run, save_on_server, lut_name, unsharp_mask, unsharp_params, count_stdin):
    """
    Generate images with common parameters and different prompts.

    If an argument is a filename, read all metadata from it (accepts PNG,
    JPG, and JSON files) and use as params for generating an image. Note
    that SwarmUI stores metadata in the PNG-specific 'parameters' field,
    and for JPG in the EXIF 'UserComment' field. The JSON format is
    a single dict containing key/value pairs (the same format generated
    by "sui params -j").

    If one or more non-file arguments are passed, use them as separate
    prompts, generatimg one image for each.

    If no arguments are passed, read one-line prompts from STDIN and
    generate one image for each.
    """        

    s = swarmui(
        proto=ctx.parent.params['proto'],
        host=ctx.parent.params['host'],
        port=ctx.parent.params['port']
    )
    s.params = ctx.parent.params
    if s.params['pre'] and '/' in s.params['pre']:
        outdir = os.path.dirname(s.params['pre'])
        if not os.path.exists(outdir):
            raise click.ClickException(f"directory '{outdir}' does not exist")
    session_id = s.create_session()
    s.session_id = session_id
    if sources:
        images = list(sources)
        count_stdin = len(images)
    else:
        images = sys.stdin
    seq = s.params['seq']
    outname=None
    with click.progressbar(images, length=count_stdin, item_show_func=lambda a: outname) as bar:
        for image in bar:
            notes = list()
            if os.path.isfile(image):
                image_params = get_file_params(image)
                # strip previous-gen's requests, to avoid surprises
                for noise in ['imageformat', 'donotsave']:
                    if noise in image_params:
                        del image_params[noise]
                # store original filename in metadata (transferred to EXIF)
                notes.append(f"source:{os.path.basename(image)}")
            else:
                image_params = { "prompt": image.rstrip() }
            if rules:
                notes.append(f"rules:{','.join(rules)}")
                for rule_arg in rules:
                    for rule in rule_arg.split(','):
                        image_params = s.merge_params([image_params,
                            s.get_rule_params(rule)])
                for param in array_params:
                    if param in image_params and type(image_params[param]) is str:
                        image_params[param] = [image_params[param]]
            if params:
                for param_arg in params:
                    for param in param_arg.split(','):
                        k, v = param.split('=')
                        image_params[k] = v
            if model:
                model_fullname = substring_match(model,
                        [x['name'] for x in s.get_models()],
                        match_type='model')
                image_params['model'] = model_fullname
            if loras:
                if 'loras' not in image_params:
                    image_params['loras'] = list()
                new_loras = list(loras)
                # don't add the same lora twice in re-gens!
                for lora in loras:
                    if ':' in lora:
                        loraname, rest = lora.split(':', 1)
                        if loraname in image_params['loras']:
                            new_loras.remove(lora)
                loras = new_loras
                if 'loraweights' not in image_params:
                    image_params['loraweights'] = list()
                for lora in loras:
                    loraweight = "1"
                    if ':' in lora:
                        lora, loraweight = lora.split(':', 1)
                    lora_fullname = substring_match(lora,
                        [x['name'] for x in s.get_models(type='LoRA')],
                        match_type='LoRA')
                    image_params['loras'].append(lora_fullname)
                    image_params['loraweights'].append(loraweight)
                # lorasectionconfinement is only present if any lora uses it
                # global=0, base=5, refiner=1
                use_confine = False
                if 'lorasectionconfinement' in image_params:
                    ls_confine = list(image_params['lorasectionconfinement'])
                else:
                    ls_confine = list()
                for i,loraweight in enumerate(image_params['loraweights']):
                    if i < len(ls_confine):
                        continue
                    if ':' in loraweight:
                        l_weight, l_section = loraweight.split(':')
                        image_params['loraweights'][i] = l_weight
                        ls_confine.append('5' if l_section == 'base' else '1')
                        use_confine = True
                    else:
                        ls_confine.append('0')
                if use_confine:
                    image_params['lorasectionconfinement'] = ls_confine
            s.unsharp_mask = unsharp_mask
            if '/' in unsharp_params:
                s.um_r, s.um_p, s.um_t = unsharp_params.split('/')
            if unsharp_mask:
                notes.append(f"sharp:{','.join((s.um_r,s.um_p,s.um_t))}")
            if lut_name:
                lut_strength = 1.0
                if ':' in lut_name:
                    lut_name, lut_strength = lut_name.split(':')
                match = substring_match(lut_name, s.get_luts(), match_type='LUT')
                image_params['lutname'] = match
                image_params['lutlutstrength'] = lut_strength
                image_params['lutlogspace'] = False
            if 'sidelength' in image_params:
                sidelength = int(image_params['sidelength'])
            else:
                sidelength = 1024
            if 'rounding' in image_params:
                rounding = image_params['rounding']
            else:
                rounding = 64
            # TODO: apply to aspect set in rules as well
            # TODO: once width/height finalized, force params['aspectratio']
            # to 'Custom' and nuke params['sidelength']
            if 'aspect' in s.params and s.params['aspect'] is not None:
                if 'sidelength' in s.params and s.params['sidelength'] is not None:
                    if '/' in s.params['sidelength']:
                        sidelength, rounding = s.params['sidelength'].split('/')
                    else:
                        sidelength = s.params['sidelength']
                        rounding = 64
                    sidelength = int(sidelength)
                width, height = get_aspect_pixels(s.params['aspect'],
                    side=sidelength, rounding=int(rounding))
                image_params['width'] = width
                image_params['height'] = height
            s.crop = None
            if 'fix_resolution' in s.params and s.params['fix_resolution']:
                image_params['fix_resolution'] = s.params['fix_resolution']
            if 'fix_resolution' in image_params:
                notes.append('fixres:true')
                old_w = int(image_params['width'])
                old_h = int(image_params['height'])
                if old_w % 64 > 0:
                    new_w = (old_w // 64 + 1) * 64
                else:
                    new_w = old_w
                if old_h % 64 > 0:
                    new_h = (old_h // 64 + 1) * 64
                else:
                    new_h = old_h
                if new_w > old_w or new_h > old_h:
                    delta_w = (new_w - old_w) // 2;
                    delta_h = (new_h - old_h) // 2;
                    s.crop = (delta_w, delta_h, old_w + delta_w, old_h + delta_h)
                    notes.append(f"crop:{','.join([str(x) for x in s.crop])}")
                    if 'refinerupscale' in image_params:
                        mul = float(image_params['refinerupscale'])
                        s.crop = tuple([int(mul * i) for i in s.crop])
                    elif 'seedvrupscaleby' in image_params:
                        mul = float(image_params['seedvrupscaleby'])
                        s.crop = tuple([int(mul * i) for i in s.crop])
                    image_params['width'] = new_w
                    image_params['height'] = new_h
            if 'webp_output' in s.params and s.params['webp_output']:
                notes.append('webp:true')
                ext = 'webp'
            elif 'jpeg_output' in s.params and s.params['jpeg_output']:
                notes.append('jpg:true')
                ext = 'jpg'
            else:
                ext = 'png'
            outname = format_filename(pre=s.params['pre'],
                set=s.params['set'], pad=s.params['pad'], seq=seq,
                template=ctx.parent.params['template'], ext=ext)
            while os.path.isfile(outname):
                if not re.search(r'\$seq', ctx.parent.params['template']):
                    # prevent infinite loop if no $seq in template
                    break
                seq += 1
                outname = format_filename(pre=s.params['pre'],
                    set=s.params['set'], pad=s.params['pad'], seq=seq,
                    template=ctx.parent.params['template'], ext=ext)
            image_params['personalnote'] = ';'.join(notes)
            if dry_run:
                print(f"output file: {outname}")
                print(f"session_id: {session_id}")
                print(json.dumps(image_params, indent=4))
            else:
                image = s.generate_image(image_params, session=session_id,
                    outfile=outname)
            seq += 1

@cli.command()
@click.option('-j', '--json', 'json_output', is_flag=True,
    help='generate JSON output instead of default K=V')
@click.option('-v', '--verbose', is_flag=True,
    help='includes all metadata; implies --json')
@click.option('-p', '--prompt', is_flag=True,
    help='print just the prompt(s), one per line')
@click.argument('files', nargs=-1)
@click.pass_context
def params(ctx, json_output, verbose, prompt, files):
    """dump parameters from JSON, PNG, and JPG files"""
    if verbose:
        json_output = True
    output = list()
    for file in files:
        params = get_file_params(file, verbose)
        if params:
            if prompt:
                print(params['prompt'])
            elif json_output:
                params['_filename'] = file
                output.append(params)
            else:
                print(f'filename={file}')
                for k in params:
                    print(f'{k}={params[k]}')
                if len(files) > 1:
                    print()
    if output:
        if len(output) > 1:
            print(json.dumps(output, sort_keys=True, indent=4))
        else:
            print(json.dumps(output[0], sort_keys=True, indent=4))

@cli.command()
@click.option('-o', '--original-prompt', is_flag=True,
    help='if original_prompt is present, print that instead')
@click.option('-e', '--enhanced-prompt', is_flag=True,
    help='if "Enhanced Prompt" field is present, print that instead')
@click.argument('files', nargs=-1)
@click.pass_context
def prompt(ctx, original_prompt, enhanced_prompt, files):
    """shortcut for 'params -p'"""
    for file in files:
        if original_prompt or enhanced_prompt:
            params = get_file_params(file, verbose=True)
        else:
            params = get_file_params(file)
        if params:
            if original_prompt:
                if 'sui_extra_data' in params:
                    if 'original_prompt' in params['sui_extra_data']:
                        print(params['sui_extra_data']['original_prompt'])
                    else:
                        print(params['sui_image_params']['prompt'])
            elif enhanced_prompt:
                if 'sui_extra_data' in params:
                    if 'Enhanced Prompt' in params['sui_extra_data']:
                        print(params['sui_extra_data']['Enhanced Prompt'])
                    else:
                        print(params['sui_image_params']['prompt'])
            else:
                print(params['prompt'])

@cli.command()
@click.option('-v', '--verbose', is_flag=True,
    help='print contents of all rules for ~/.sui')
@click.pass_context
def list_rules(ctx, verbose):
    """list all rules defined in ~/.sui or default config"""
    s = swarmui()
    for rule in s.list_rules():
        if verbose:
            print(f"[{rule}]")
            keys = s.get_rule_params(rule)
            for k in keys:
                print(f"{k}={keys[k]}")
            print()
        else:
            print(rule)

@cli.command()
@click.option('-t', '--type', default='base', 
    help='model type (default "base")',
    type=click.Choice(['base', 'lora', 'vae']))
@click.option('-v', '--verbose', is_flag=True,
    help='print more detail about each model')
@click.argument('search', nargs=-1)
@click.pass_context
def list_models(ctx, type, verbose, search):
    """print list of available models"""
    subtype = 'Stable-Diffusion'
    match type:
        case 'lora':
            subtype = 'LoRA'
        case 'vae':
            subtype = 'VAE'
    s = swarmui(
        proto=ctx.parent.params['proto'],
        host=ctx.parent.params['host'],
        port=ctx.parent.params['port']
    )
    s.params = ctx.parent.params
    s.session_id = s.create_session()
    for model in s.get_models(type=subtype):
        found = True
        if search:
            found = False
            for key in ['name', 'architecture', 'compat_class']:
                if key in model and model[key] and search[0].casefold() in model[key].casefold():
                    found = True
        if found:
            if verbose:
                print(model['title'])
                for key in ['name', 'architecture', 'compat_class', 'resolution', 'trigger_phrase']:
                    if key in model and model[key]:
                        print(f'    {key}={model[key]}')
                if 'description' in model and model['description']:
                    url = re.search('(https://civitai.com/[^"]+)(?:")',
                        model['description'])
                    if url:
                        print(f'    url={url.group(1)}')
                    
            else:
                print(os.path.splitext(model['name'])[0])

@cli.command()
@click.argument('search', nargs=-1)
@click.pass_context
def list_luts(ctx, search):
    """print list of available LUTs"""
    s = swarmui(
        proto=ctx.parent.params['proto'],
        host=ctx.parent.params['host'],
        port=ctx.parent.params['port']
    )
    s.params = ctx.parent.params
    s.session_id = s.create_session()
    if search:
        for lut in s.get_luts():
            if search[0].casefold() in lut.casefold():
                print(lut)
    else:
        for lut in s.get_luts():
            print(lut)

def print_server_param(param, verbose):
    print(f"{param['id']} ({param['name']})")
    if verbose:
        desc = '    ' + re.sub(r'^\n+', '', param['description'])
        print(re.sub('\n', '\n    ', desc))
        if type(param['values']) is list and len(param['values']) > 0:
            print('    Values:')
            for v in param['values']:
                print(f'        {v}')
        elif param['max'] > 0.0:
            print(f"    Range: {param['min']} - {param['max']}")
        print()

@cli.command()
@click.option('-v', '--verbose', is_flag=True,
    help='print more detail about each parameter')
@click.argument('search', nargs=-1)
@click.pass_context
def list_params(ctx, search, verbose):
    """print list of T2I params available on the server (including active extensions)"""
    s = swarmui(
        proto=ctx.parent.params['proto'],
        host=ctx.parent.params['host'],
        port=ctx.parent.params['port']
    )
    s.params = ctx.parent.params
    s.session_id = s.create_session()
    if search:
        for param in s.get_server_params():
            if search[0].casefold() in param['id'].casefold():
                print_server_param(param, verbose)
    else:
        for param in s.get_server_params():
            print_server_param(param, verbose)

@cli.command()
@click.option('-n', '--dry-run', is_flag=True,
    help='just print the before/after filenames')
@click.argument('files', nargs=-1)
@click.pass_context
# TODO: add -j/-w support to convert all to JPEG/WEBP
def rename(ctx, dry_run, files):
    """
    rename files to use a consistent format based on --pre|set|seq;
    preserves existing file extension.
    """
    params = ctx.parent.params
    seq = params['seq']
    for file in files:
        base, ext = os.path.splitext(file)
        ext = ext.removeprefix('.')
        outname = format_filename(pre=params['pre'],
            set=params['set'], pad=params['pad'], seq=seq, ext=ext,
            template=ctx.parent.params['template'])
        if dry_run:
            print(file, outname)
        else:
            try:
                os.rename(file, outname)
            except Exception as e:
                raise click.ClickException(f"rename '{file}' to '{outname}': {e}")
        seq += 1


# TODO: add a generic "mod" command that can run jpg, webp, resize,
# unsharp, and crop; make the other commands wrappers for it, so they
# all inherit the same behaviors with less code duplication.

@cli.command()
@click.option('-n', '--dry-run', is_flag=True,
    help='just print the before/after filenames')
@click.option('-r', '--resize', default=100,
    help='percentage to resize image to (default: no change)')
@click.argument('files', nargs=-1)
@click.pass_context
def jpg(ctx, dry_run, resize, files):
    """convert PNG files to JPG, preserving metadata and optionally resizing"""
    for file in files:
        if os.path.isfile(file):
            params = json.dumps(get_file_params(file, True))
            with Image.open(file) as image:
                base, ext = os.path.splitext(file)
                outname = f"{base}.jpg"
                ops = dict()
                if resize < 100:
                    ops['size'] = resize
                if dry_run:
                    print(file, outname)
                else:
                    ops['meta'] = params
                    ops['jpg'] = True
                    ops['save'] = outname
                    process(ops).apply(image)


@cli.command()
@click.option('-n', '--dry-run', is_flag=True,
    help='just print the before/after filenames')
@click.option('-r', '--resize', default=100,
    help='percentage to resize image to (default: no change)')
@click.argument('files', nargs=-1)
@click.pass_context
def webp(ctx, dry_run, resize, files):
    """convert PNG files to WEBP, with stealth metadata and optionally resizing"""
    for file in files:
        if os.path.isfile(file):
            params = json.dumps(get_file_params(file, True))
            with Image.open(file) as image:
                base, ext = os.path.splitext(file)
                outname = f"{base}.webp"
                ops = dict()
                if resize < 100:
                    ops['size'] = resize
                if dry_run:
                    print(file, outname)
                else:
                    ops['meta'] = params
                    ops['webp'] = True
                    ops['save'] = outname
                    process(ops).apply(image)


@cli.command()
@click.option('-n', '--dry-run', is_flag=True,
    help='just print the before/after filenames')
@click.option('-r', '--resize', default=50,
    help='percentage to resize image to (default: 50%)')
@click.option('-s', '--shortside', type=int,
    help='scale short side of image to argument (default: no change)')
@click.option('-l', '--longside', type=int,
    help='scale long side of image to argument (default: no change)')
@click.argument('files', nargs=-1)
@click.pass_context
def resize(ctx, dry_run, resize, longside, shortside, files):
    """resize PNG/JPG/WEBP files (default 50%), preserving metadata"""
    if ctx.parent.params['webp_output']:
        newext = 'webp'
    elif ctx.parent.params['jpeg_output']:
        newext = 'jpg'
    else:
        newext = 'png'
    for file in files:
        if os.path.isfile(file):
            params = json.dumps(get_file_params(file, True))
            with Image.open(file) as image:
                ops = dict()
                base, oldext = os.path.splitext(file)
                oldext = oldext.lstrip('.').lower()
                if newext in ['jpg', 'webp']:
                    ops[newext] = True
                elif oldext in ['jpg', 'webp']:
                    newext = oldext
                    ops[newext] = True
                outname = f"{base}-small.{newext}"
                if resize < 100:
                    ops['size'] = resize
                if longside and longside > 0:
                    ops['longside'] = longside
                elif shortside and shortside > 0:
                    ops['shortside'] = shortside
                if dry_run:
                    print(file, outname)
                else:
                    ops['meta'] = params
                    ops['save'] = outname
                    process(ops).apply(image)

@cli.command()
@click.option('-n', '--dry-run', is_flag=True,
    help='just print the before/after filenames')
@click.option('-w', '--width', type=int,
    help='')
@click.option('-h', '--height', type=int,
    help='')
@click.option('-o', '--origin', type=str,
    help='x,y coordinates of upper left corner of cropped area')
@click.argument('files', nargs=-1)
@click.pass_context
def crop(ctx, dry_run, width, height, origin, files):
    """crop image files, preserving metadata; defaults to centered"""
    for file in files:
        if os.path.isfile(file):
            params = json.dumps(get_file_params(file, True))
            with Image.open(file) as image:
                ops = dict()
                iw, ih = image.size
                base, ext = os.path.splitext(file)
                ext = ext.lstrip('.')
                if ctx.parent.params['webp_output']:
                    ops['webp'] = True
                    ext = 'webp'
                elif ctx.parent.params['jpeg_output']:
                    ops['jpg'] = True
                    ext = 'jpg'
                elif ext.lower() != 'png':
                    ops[ext.lower()] = True
                else:
                    ext = 'png'
                outname = f"{base}-crop.{ext}"
                ops['meta'] = params
                ops['save'] = outname
                if origin and ',' in origin:
                    x, y = (int(x) for x in origin.split(','))
                    if x + width > iw or y + height > ih:
                        print(f"{file}: can't be cropped to {width}x{height} from origin {x},{y}")
                        del ops['save']
                elif iw > width or ih > height:
                    x = (iw - width) // 2
                    y = (ih - height) // 2
                else:
                    print(f"{file}: can't be cropped to {width}x{height}")
                    del ops['save']
                ops['crop'] = (x, y, x+width, y+height)
                ops['meta'] = params
                if dry_run:
                    print(file, outname, x, y, x+width, y+height)
                elif 'save' in ops:
                    process(ops).apply(image)


@cli.command()
@click.option('-g', '--grid', type=int, default=5,
    help='NxN grid to pixelize images to')
@click.option('-p', '--palette', type=int, default=64,
    help='size of palette to posterize images to')
@click.argument('files', nargs=-1)
@click.pass_context
def retro(ctx, grid, palette, files):
    """pixelize and flatten the colors to emulate retro game images"""
    for file in files:
        if os.path.isfile(file):
            params = json.dumps(get_file_params(file, True))
            with Image.open(file) as image:
                ops = dict()
                base, ext = os.path.splitext(file)
                ext = ext.lstrip('.')
                if ctx.parent.params['webp_output']:
                    ops['webp'] = True
                    ext = 'webp'
                elif ctx.parent.params['jpeg_output']:
                    ops['jpg'] = True
                    ext = 'jpg'
                elif ext.lower() != 'png':
                    ops[ext.lower()] = True
                else:
                    ext = 'png'
                outname = f"{base}-retro.{ext}"
                ops['meta'] = params
                ops['save'] = outname
                ops['retro'] = (grid, palette)
                process(ops).apply(image)


@cli.command()
@click.option('-n', '--name', type=str,
    help='name of preset (defaults to first image filename)')
# TODO: implement include/exclude/all
@click.argument('files', nargs=-1)
@click.pass_context
def preset(ctx, name, files):
    """merge params from images and create a preset on the server"""
    s = swarmui(
        proto=ctx.parent.params['proto'],
        host=ctx.parent.params['host'],
        port=ctx.parent.params['port']
    )
    s.params = ctx.parent.params
    s.session_id = s.create_session()
    params = dict()
    for file in files:
        if os.path.isfile(file):
            file_params = get_file_params(file)
            if not params:
                params = file_params
            else:
                params = s.merge_params([params, file_params])
    for noise in invalid_params:
        if noise in params:
            del params[noise]
    for exclude in preset_exclude_params:
        if exclude in params:
            del params[exclude]
    for p in params.copy():
        if params[p] == "":
            del params[p]
    for fixup in array_params:
        if fixup in params:
            _array2str(params, fixup)
    if name is None:
        name = os.path.split(os.path.splitext(files[0])[0])[1]
    s.create_preset(name, params)


@cli.command()
@click.pass_context
def status(ctx):
    "return server/backend status"
    s = swarmui(
        proto=ctx.parent.params['proto'],
        host=ctx.parent.params['host'],
        port=ctx.parent.params['port']
    )
    session_id = s.create_session()
    response = s._post("/API/GetGlobalStatus",
        params={'session_id': session_id})
    print(json.dumps({
        'status': response['status'],
        'backend_status': response['backend_status']}, indent=4))

def substring_match(item:str, match_list:list, /, match_type='match'):
    """
    do a case-sensitive substring match of a list, returning a single
    match, and exiting with an error for multiple or zero matches
    """
    matches = [x for x in match_list if item.casefold() in x.casefold()]
    if len(matches) > 1:
        raise click.ClickException(f"Error: ambiguous {match_type} '{item}', matches:\n  {'\n  '.join(matches)}")
    elif len(matches) == 0:
        raise click.ClickException(f"Error: {match_type} '{item}' not found on server")
    return matches[0]


def format_filename(*, pre="swarmui", set="img", seq=1,
    pad=4, ext="png", template:str):
    """return a consistently-formatted filename for a sequenced image"""
    if template:
        if not re.search(r'\..+$', template):
            template += '.$ext'
        now = datetime.now()
        # TODO: add more filename-formatting variables
        return Template(template).safe_substitute({
            'pre': pre,
            'set': set,
            'seq': str(seq).zfill(pad),
            'ext': ext,
            'ymd': now.strftime('%Y%m%d'),
            'hms': now.strftime('%H%M%S')
        })
    else:
        return f"{pre}-{set}-{seq}.{ext}"


def get_aspect_pixels(ratio:str, *, side=1024, rounding=64):
    """calculate best XxY-pixel approximation for aspect ratio"""
    if 'x' in ratio:
        # user requested specific width x height
        width, height = [int(x) for x in ratio.split('x')]
        return width, height
    elif ':' not in ratio:
        a_w = 1.0
        a_h = 1.0
    else:
        a_w, a_h = [float(x) for x in ratio.split(':')]
    scale = math.sqrt(side * side / (a_w * a_h))
    ideal_w = a_w * scale
    ideal_h = a_h * scale
    width = int(ideal_w) - (int(ideal_w) % rounding)
    height = int(ideal_h) - (int(ideal_h) % rounding)
    while width * height > side * side and width > 0 and height > 0:
        if width >= height:
            width -= rounding
        else:
            height -= rounding
    return width, height


if __name__ == '__main__':
    cli()
