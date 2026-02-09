import os
import sys
import warnings
import logging
import argparse

# CRITICAL: Check if this is a help command before setting MCP mode
_is_help_command = any(arg in ['--help', '-h', '--version', '-v'] for arg in sys.argv)

# CRITICAL: Set MCP mode BEFORE any logging to ensure clean stdout
# But not if this is a help command - in that case, we want normal stdout
if not _is_help_command:
    os.environ['MCP_MODE'] = os.environ.get('MCP_MODE', '1')

# CRITICAL: Completely disable all potential stdout pollution sources
# This must be done BEFORE any other imports or operations

# 1. Disable all warnings that might go to stdout/stderr
warnings.filterwarnings("ignore")
warnings.simplefilter("ignore")

# 2. Completely disable the standard logging system
logging.disable(logging.CRITICAL)

# 3. Set environment variables to prevent ANSI escape sequences
os.environ['NO_COLOR'] = '1'
os.environ['TERM'] = 'dumb'
os.environ['FORCE_COLOR'] = '0'
os.environ['COLORTERM'] = ''
os.environ['ANSI_COLORS_DISABLED'] = '1'
os.environ['PYTHONUNBUFFERED'] = '1'
os.environ['PYTHONIOENCODING'] = 'utf-8'

# 4. Create a custom stdout wrapper to catch any accidental writes
class StdoutProtector:
    """Protects stdout from any non-MCP content"""
    def __init__(self, original_stdout):
        self.original = original_stdout
        self.buffer = ""

    def write(self, text):
        # Only allow JSON-like content or empty strings
        if not text or text.isspace():
            self.original.write(text)
        elif text.strip().startswith(('{', '[', '"')) or text.strip() == '':
            self.original.write(text)
        else:
            # Silently drop non-JSON content
            pass

    def flush(self):
        self.original.flush()

    def readable(self):
        """Delegate readable() method to original stdout"""
        return getattr(self.original, 'readable', lambda: False)()

    def writable(self):
        """Delegate writable() method to original stdout"""
        return getattr(self.original, 'writable', lambda: True)()

    def seekable(self):
        """Delegate seekable() method to original stdout"""
        return getattr(self.original, 'seekable', lambda: False)()

    def __getattr__(self, name):
        return getattr(self.original, name)

# Apply stdout protection in MCP mode VERY EARLY, before any imports
# if os.getenv('MCP_MODE') == '1':
    # sys.stdout = StdoutProtector(sys.stdout)

# 5. Don't redirect stderr in MCP mode - let it work normally
# MCP servers can use stderr for logging, only stdout needs protection
_stderr_redirected = False
_stderr_backup = None

# Now we can safely import other modules
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from typing import Dict, Any, List, Optional
try:
    from futu import OpenQuoteContext, OpenSecTradeContext, TrdMarket, SecurityFirm, RET_OK
except ImportError as e:
    # In MCP mode, we should avoid printing to stdout/stderr
    # Log to file only
    logger.error(f"Failed to import futu: {e}")
    sys.exit(1)

try:
    from futu import Plate
except ImportError:
    # Fallback for older futu-api versions without Plate enum
    class Plate:  # type: ignore[no-redef]
        ALL = "ALL"
        INDUSTRY = "INDUSTRY"
        CONCEPT = "CONCEPT"
        REGION = "REGION"
import json
import asyncio
from loguru import logger
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP, Context
from mcp.types import TextContent, PromptMessage
from mcp.server import Server
from mcp.server.session import ServerSession
import atexit
import signal
import fcntl
import psutil
import time
from datetime import datetime, timedelta

# Get the user home directory and create logs directory there
home_dir = os.path.expanduser("~")
log_dir = os.path.join(home_dir, "logs")
os.makedirs(log_dir, exist_ok=True)

# CRITICAL: Configure logging to be MCP-compatible
# According to MCP best practices, we should:
# 1. Never write to stdout (reserved for MCP JSON communication)
# 2. Use file logging for debugging
# 3. Use MCP Context for operational logging when available
# 4. Suppress third-party library logs that might pollute output

# Completely silence warnings and third-party logs
warnings.filterwarnings("ignore")

# Configure loguru for file-only logging
logger.remove()  # Remove all default handlers

# CRITICAL: In MCP mode, ensure NO stderr output at all
if os.getenv('MCP_MODE') == '1':
    # Remove any remaining handlers that might output to stderr
    logger.remove()
    # Add only file handler - NO console output
    logger.add(
        os.path.join(log_dir, "futu_mcp_server.log"),
        rotation="500 MB",
        retention="10 days",
        level="DEBUG",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level} | {name} | {message}",
        enqueue=True,  # Thread-safe logging
        backtrace=True,
        diagnose=True
    )
else:
    # Non-MCP mode: add file handler
    logger.add(
        os.path.join(log_dir, "futu_mcp_server.log"),
        rotation="500 MB",
        retention="10 days",
        level="DEBUG",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level} | {name} | {message}",
        enqueue=True,  # Thread-safe logging
        backtrace=True,
        diagnose=True
    )

# Only add stderr logging if explicitly in debug mode and not in MCP mode
if os.getenv('FUTU_DEBUG_MODE') == '1' and not os.getenv('MCP_MODE') == '1':
    logger.add(
        sys.stderr,
        level="INFO",
        format="{time:HH:mm:ss} | {level} | {message}",
        colorize=False,
        filter=lambda record: record["level"].name in ["INFO", "WARNING", "ERROR", "CRITICAL"]
    )

# Suppress all third-party library logging to prevent stdout pollution
logging.disable(logging.CRITICAL)

# Set up null handlers for problematic loggers
class NullHandler(logging.Handler):
    def emit(self, record):
        pass

null_handler = NullHandler()
root_logger = logging.getLogger()
root_logger.addHandler(null_handler)
root_logger.setLevel(logging.CRITICAL + 1)

# Specifically silence known problematic loggers
for logger_name in [
    'mcp', 'fastmcp', 'futu', 'uvicorn', 'asyncio',
    'websockets', 'aiohttp', 'urllib3', 'requests'
]:
    lib_logger = logging.getLogger(logger_name)
    lib_logger.disabled = True
    lib_logger.addHandler(null_handler)
    lib_logger.setLevel(logging.CRITICAL + 1)
    lib_logger.propagate = False

# Even more aggressive suppression for futu library
# This is critical because futu library may output logs during connection
try:
    # Suppress futu library logging completely
    futu_logger = logging.getLogger('futu')
    futu_logger.disabled = True
    futu_logger.setLevel(logging.CRITICAL + 1)
    futu_logger.propagate = False

    # Suppress specific futu sub-modules that are known to output logs
    for sub_logger_name in [
        'futu', 'futu.common', 'futu.quote', 'futu.trade',
        'futu.common.constant', 'futu.common.sys_utils',
        'futu.quote.open_quote_context', 'futu.quote.quote_response_handler',
        'futu.trade.open_trade_context', 'futu.trade.trade_response_handler',
        'futu.common.open_context_base', 'futu.common.network_manager'
    ]:
        sub_logger = logging.getLogger(sub_logger_name)
        sub_logger.disabled = True
        sub_logger.setLevel(logging.CRITICAL + 1)
        sub_logger.propagate = False

    # Also redirect any direct print statements from futu to a file
    if os.getenv('MCP_MODE') == '1':
        # Create a special log file for futu connection logs
        home_dir = os.path.expanduser("~")
        log_dir = os.path.join(home_dir, "logs")
        os.makedirs(log_dir, exist_ok=True)

        futu_conn_log_file = os.path.join(log_dir, "futu_connection.log")
        futu_conn_log = open(futu_conn_log_file, 'a')

        # This is a last resort to catch any print statements from futu
        # We'll redirect stderr to this file temporarily during connection
        # and then restore it to devnull
except Exception as e:
    # If we can't set up additional logging, continue anyway
    pass

# MCP-compatible logging helper functions
async def log_to_mcp(ctx: Context, level: str, message: str):
    """Send log message through MCP Context when available"""
    try:
        if level.upper() == "DEBUG":
            await ctx.debug(message)
        elif level.upper() == "INFO":
            await ctx.info(message)
        elif level.upper() == "WARNING":
            await ctx.warning(message)
        elif level.upper() == "ERROR":
            await ctx.error(message)
        else:
            await ctx.info(f"[{level}] {message}")
    except Exception:
        # Fallback to file logging if MCP context fails
        logger.log(level.upper(), message)

def safe_log(level: str, message: str, ctx: Context = None):
    """Safe logging that uses MCP context when available, file logging otherwise"""
    # Always log to file
    logger.log(level.upper(), message)

    # Also send to MCP if context is available
    if ctx and os.getenv('MCP_MODE') == '1' and not _stderr_redirected:
        try:
            import asyncio
            loop = asyncio.get_event_loop()
            if loop.is_running():
                asyncio.create_task(log_to_mcp(ctx, level, message))
        except Exception:
            pass  # Ignore MCP logging errors

# Only log to file, never to stdout/stderr in MCP mode
# These logs will only be written to file, not to stdout/stderr

# Get project root directory
project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# PID file path
PID_FILE = os.path.join(project_root, '.futu_mcp.pid')
LOCK_FILE = os.path.join(project_root, '.futu_mcp.lock')

# Global variables
quote_ctx = None
trade_ctx = None
lock_fd = None
_is_shutting_down = False
_is_trade_initialized = False
_futu_host = '127.0.0.1'
_futu_port = 11111

def is_process_running(pid):
    """Check if a process with given PID is running"""
    try:
        return psutil.pid_exists(pid)
    except:
        return False

def cleanup_stale_processes():
    """Clean up any stale Futu processes"""
    global _is_shutting_down
    if _is_shutting_down:
        return
        
    try:
        # 只检查 PID 文件中的进程
        if os.path.exists(PID_FILE):
            try:
                with open(PID_FILE, 'r') as f:
                    old_pid = int(f.read().strip())
                    if old_pid != os.getpid():
                        try:
                            old_proc = psutil.Process(old_pid)
                            if any('futu_stock_mcp_server' in cmd for cmd in old_proc.cmdline()):
                                logger.info(f"Found stale process {old_pid}")
                                old_proc.terminate()
                                try:
                                    old_proc.wait(timeout=3)
                                except psutil.TimeoutExpired:
                                    old_proc.kill()
                        except (psutil.NoSuchProcess, psutil.AccessDenied):
                            pass
            except (IOError, ValueError):
                pass
            
            # 清理 PID 文件
            try:
                os.unlink(PID_FILE)
            except OSError:
                pass
                
        # 清理锁文件
        if os.path.exists(LOCK_FILE):
            try:
                os.unlink(LOCK_FILE)
            except OSError:
                pass
                
    except Exception as e:
        logger.error(f"Error cleaning up stale processes: {str(e)}")

def cleanup_connections():
    """Clean up Futu connections"""
    global quote_ctx, trade_ctx
    try:
        if quote_ctx:
            try:
                quote_ctx.close()
                logger.info("Successfully closed quote context")
            except Exception as e:
                logger.error(f"Error closing quote context: {str(e)}")
            quote_ctx = None
        
        if trade_ctx:
            try:
                trade_ctx.close()
                logger.info("Successfully closed trade context")
            except Exception as e:
                logger.error(f"Error closing trade context: {str(e)}")
            trade_ctx = None
            
        # 等待连接完全关闭
        time.sleep(1)
    except Exception as e:
        logger.error(f"Error during connection cleanup: {str(e)}")

def release_lock():
    """Release the process lock"""
    global lock_fd
    try:
        if lock_fd is not None:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
            lock_fd = None
        if os.path.exists(LOCK_FILE):
            os.unlink(LOCK_FILE)
        if os.path.exists(PID_FILE):
            os.unlink(PID_FILE)
    except Exception as e:
        logger.error(f"Error releasing lock: {str(e)}")

def cleanup_all():
    """Clean up all resources on exit"""
    global _is_shutting_down
    if _is_shutting_down:
        return
    _is_shutting_down = True
    
    cleanup_connections()
    release_lock()
    cleanup_stale_processes()

def signal_handler(signum, frame):
    """Handle process signals"""
    global _is_shutting_down
    if _is_shutting_down:
        logger.info("Already shutting down, forcing exit...")
        os._exit(1)
        
    # 只处理 SIGINT 和 SIGTERM
    if signum not in (signal.SIGINT, signal.SIGTERM):
        return
        
    logger.info(f"Received signal {signum}, cleaning up...")
    _is_shutting_down = True

    try:
        cleanup_all()
        logger.info("Cleanup completed, exiting...")
    except Exception as e:
        logger.error(f"Error during cleanup: {e}")
    finally:
        # 强制退出，确保进程能够终止
        os._exit(0)

# Register cleanup functions
atexit.register(cleanup_all)
signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)

def acquire_lock():
    """Try to acquire the process lock"""
    try:
        # 先检查 PID 文件
        if os.path.exists(PID_FILE):
            try:
                with open(PID_FILE, 'r') as f:
                    old_pid = int(f.read().strip())
                    if old_pid != os.getpid() and psutil.pid_exists(old_pid):
                        try:
                            old_proc = psutil.Process(old_pid)
                            if any('futu_stock_mcp_server' in cmd for cmd in old_proc.cmdline()):
                                logger.error(f"Another instance is already running (PID: {old_pid})")
                                return None
                        except (psutil.NoSuchProcess, psutil.AccessDenied):
                            pass
            except (IOError, ValueError):
                pass
        
        # 创建锁文件
        lock_fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except IOError:
            os.close(lock_fd)
            return None
            
        # 写入 PID 文件
        with open(PID_FILE, 'w') as f:
            f.write(str(os.getpid()))
            
        return lock_fd
    except Exception as e:
        logger.error(f"Failed to acquire lock: {str(e)}")
        if 'lock_fd' in locals():
            try:
                os.close(lock_fd)
            except:
                pass
        return None

def init_quote_connection():
    """Initialize quote connection only"""
    global quote_ctx, _futu_host, _futu_port
    
    try:
        # Check if OpenD is running by attempting to get global state
        try:
            temp_ctx = OpenQuoteContext(
                host=_futu_host,
                port=_futu_port
            )
            ret, _ = temp_ctx.get_global_state()
            temp_ctx.close()
            if ret != RET_OK:
                logger.error("OpenD is not running or not accessible")
                return False
        except Exception as e:
            logger.error(f"Failed to connect to OpenD: {str(e)}")
            return False

        # Initialize Futu connection
        quote_ctx = OpenQuoteContext(
            host=_futu_host,
            port=_futu_port
        )
        logger.info("Successfully connected to Futu Quote API")
        return True
        
    except Exception as e:
        logger.error(f"Failed to initialize quote connection: {str(e)}")
        cleanup_connections()
        return False

def init_trade_connection():
    """Initialize trade connection only"""
    global trade_ctx, _is_trade_initialized, _futu_host, _futu_port
    
    if _is_trade_initialized and trade_ctx:
        return True
        
    try:
        # Initialize trade context with proper market access
        trade_env = os.getenv('FUTU_TRADE_ENV', 'SIMULATE')
        security_firm = getattr(SecurityFirm, os.getenv('FUTU_SECURITY_FIRM', 'FUTUSECURITIES'))
        
        trd_market = os.getenv('FUTU_TRD_MARKET', 'HK')
        
        # 创建交易上下文
        trade_ctx = OpenSecTradeContext(
            filter_trdmarket=trd_market,
            host=_futu_host,
            port=_futu_port,
            security_firm=security_firm
        )
            
        # 等待连接就绪
        time.sleep(1)
            
        # 验证连接状态
        if not trade_ctx:
            raise Exception("Failed to create trade context")
            
        # Set trade environment
        if hasattr(trade_ctx, 'set_trade_env'):
            ret, data = trade_ctx.set_trade_env(trade_env)
            if ret != RET_OK:
                logger.warning(f"Failed to set trade environment: {data}")
                
        # Verify account access and permissions
        ret, data = trade_ctx.get_acc_list()
        if ret != RET_OK:
            logger.warning(f"Failed to get account list: {data}")
            cleanup_connections()
            return False
            
        if data is None or len(data) == 0:
            logger.warning("No trading accounts available")
            cleanup_connections()
            return False
            
        # Convert DataFrame to records if necessary
        if hasattr(data, 'to_dict'):
            accounts = data.to_dict('records')
        else:
            accounts = data
            
        logger.info(f"Found {len(accounts)} trading account(s)")
        
        # 检查账户状态
        for acc in accounts:
            if isinstance(acc, dict):
                acc_id = acc.get('acc_id', 'Unknown')
                acc_type = acc.get('acc_type', 'Unknown')
                acc_state = acc.get('acc_state', 'Unknown')
                trd_env = acc.get('trd_env', 'Unknown')
                trd_market = acc.get('trd_market', 'Unknown')
            else:
                acc_id = getattr(acc, 'acc_id', 'Unknown')
                acc_type = getattr(acc, 'acc_type', 'Unknown')
                acc_state = getattr(acc, 'acc_state', 'Unknown')
                trd_env = getattr(acc, 'trd_env', 'Unknown')
                trd_market = getattr(acc, 'trd_market', 'Unknown')
                
            logger.info(f"Account: {acc_id}, Type: {acc_type}, State: {acc_state}, Environment: {trd_env}, Market: {trd_market}")
        
        _is_trade_initialized = True
        logger.info(f"Successfully initialized trade connection (Trade Environment: {trade_env}, Security Firm: {security_firm}, Market: {trd_market})")
        return True
            
    except Exception as e:
        logger.error(f"Failed to initialize trade connection: {str(e)}")
        cleanup_connections()
        _is_trade_initialized = False
        return False

def init_futu_connection(host: str = '127.0.0.1', port: int = 11111) -> bool:
    """
    Initialize connection to Futu OpenD.

    Args:
        host: Futu OpenD host address
        port: Futu OpenD port number

    Returns True if successful, False otherwise.
    """
    global quote_ctx, trade_ctx, _is_trade_initialized, _futu_host, _futu_port

    try:
        # Set global connection parameters
        _futu_host = host
        _futu_port = port

        # Log to file only
        logger.info(f"Initializing Futu connection to {host}:{port}")

        # Initialize quote context
        quote_ctx = OpenQuoteContext(host=host, port=port)

        # Initialize trade context if needed
        if os.getenv('FUTU_ENABLE_TRADING', '0') == '1':
            # Get trading parameters
            trade_env = os.getenv('FUTU_TRADE_ENV', 'SIMULATE')
            security_firm = os.getenv('FUTU_SECURITY_FIRM', 'FUTUSECURITIES')
            trd_market = os.getenv('FUTU_TRD_MARKET', 'HK')

            # Map environment strings to Futu enums
            trade_env_enum = {
                'REAL': TrdMarket.REAL,
                'SIMULATE': TrdMarket.SIMULATE
            }.get(trade_env, TrdMarket.SIMULATE)

            security_firm_enum = {
                'FUTUSECURITIES': SecurityFirm.FUTUSECURITIES,
                'FUTUINC': SecurityFirm.FUTUINC
            }.get(security_firm, SecurityFirm.FUTUSECURITIES)

            trd_market_enum = {
                'HK': TrdMarket.HK,
                'US': TrdMarket.US,
                'CN': TrdMarket.CN,
                'HKCC': TrdMarket.HKCC,
                'AU': TrdMarket.AU
            }.get(trd_market, TrdMarket.HK)

            # Initialize trade context
            trade_ctx = OpenSecTradeContext(
                host=host,
                port=port,
                security_firm=security_firm_enum
            )
            _is_trade_initialized = True
            logger.info("Trade context initialized successfully")

        logger.info("Futu connection initialized successfully")
        return True

    except Exception as e:
        error_msg = f"Failed to initialize Futu connection: {str(e)}"
        logger.error(error_msg)
        return False

@asynccontextmanager
async def lifespan(server: Server):
    # Startup - connections are already initialized in main()
    # No need to initialize here as it's done before mcp.run()
    try:
        yield
    finally:
        # Shutdown - ensure connections are closed
        cleanup_all()

# Create MCP server instance
mcp = FastMCP("futu-stock-server", lifespan=lifespan)

def handle_return_data(ret: int, data: Any) -> Dict[str, Any]:
    """Helper function to handle return data from Futu API
    
    Args:
        ret: Return code from Futu API
        data: Data returned from Futu API
    
    Returns:
        Dict containing either the data or error message
    """
    if ret != RET_OK:
        return {'error': str(data)}
    
    # If data is already a dict, return it directly
    if isinstance(data, dict):
        return data
    
    # If data has to_dict method, call it
    if hasattr(data, 'to_dict'):
        return data.to_dict()
    
    # If data is a pandas DataFrame, convert to dict
    if hasattr(data, 'to_dict') and callable(getattr(data, 'to_dict')):
        return data.to_dict('records')
    
    # For other types, try to convert to dict or return as is
    try:
        return dict(data)
    except (TypeError, ValueError):
        return {'data': data}

# Market Data Tools
@mcp.tool()
async def get_stock_quote(symbols: List[str], ctx: Context[ServerSession, None] = None) -> Dict[str, Any]:
    """Get stock quote data for given symbols
    
    Args:
        symbols: List of stock codes, e.g. ["HK.00700", "US.AAPL", "SH.600519"]
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
            - SH: Shanghai stocks
            - SZ: Shenzhen stocks
    
    Returns:
        Dict containing quote data including:
        - quote_list: List of quote data entries, each containing:
            - code: Stock code
            - update_time: Update time (YYYY-MM-DD HH:mm:ss)
            - last_price: Latest price
            - open_price: Opening price
            - high_price: Highest price
            - low_price: Lowest price
            - prev_close_price: Previous closing price
            - volume: Trading volume
            - turnover: Trading amount
            - turnover_rate: Turnover rate
            - amplitude: Price amplitude
            - dark_status: Dark pool status (0: Normal)
            - list_time: Listing date
            - price_spread: Price spread
            - stock_owner: Stock owner
            - lot_size: Lot size
            - sec_status: Security status
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_CODE: Invalid stock code format
        - GET_STOCK_QUOTE_FAILED: Failed to get stock quote
        
    Note:
        - Stock quote contains latest market data
        - Can request multiple stocks at once
        - Does not include historical data
        - Consider actual needs when selecting stocks
        - Handle exceptions properly
    """
    safe_log("info", f"Getting stock quotes for symbols: {symbols}", ctx)
    
    try:
        ret, data = quote_ctx.get_stock_quote(symbols)
        if ret != RET_OK:
            error_msg = f"Failed to get stock quote: {str(data)}"
            safe_log("error", error_msg, ctx)
            return {'error': error_msg}
    
        # Convert DataFrame to dict if necessary
        if hasattr(data, 'to_dict'):
            result = {
                'quote_list': data.to_dict('records')
            }
        else:
            result = {
                'quote_list': data
            }

        safe_log("info", f"Successfully retrieved quotes for {len(symbols)} symbols", ctx)
        return result

    except Exception as e:
        error_msg = f"Exception in get_stock_quote: {str(e)}"
        safe_log("error", error_msg, ctx)
        return {'error': error_msg}

@mcp.tool()
async def get_market_snapshot(symbols: List[str]) -> Dict[str, Any]:
    """Get market snapshot for given symbols
    
    Args:
        symbols: List of stock codes, e.g. ["HK.00700", "US.AAPL", "SH.600519"]
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
            - SH: Shanghai stocks
            - SZ: Shenzhen stocks
    
    Returns:
        Dict containing snapshot data including:
        - snapshot_list: List of snapshot data entries, each containing:
            - code: Stock code
            - update_time: Update time (YYYY-MM-DD HH:mm:ss)
            - last_price: Latest price
            - open_price: Opening price
            - high_price: Highest price
            - low_price: Lowest price
            - prev_close_price: Previous closing price
            - volume: Trading volume
            - turnover: Trading amount
            - turnover_rate: Turnover rate
            - amplitude: Price amplitude
            - dark_status: Dark pool status (0: Normal)
            - list_time: Listing date
            - price_spread: Price spread
            - stock_owner: Stock owner
            - lot_size: Lot size
            - sec_status: Security status
            - bid_price: List of bid prices
            - bid_volume: List of bid volumes
            - ask_price: List of ask prices
            - ask_volume: List of ask volumes
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_CODE: Invalid stock code format
        - GET_MARKET_SNAPSHOT_FAILED: Failed to get market snapshot
        
    Note:
        - Market snapshot contains latest market data
        - Can request multiple stocks at once
        - Does not include historical data
        - Consider actual needs when selecting stocks
        - Handle exceptions properly
    """
    ret, data = quote_ctx.get_market_snapshot(symbols)
    if ret != RET_OK:
        return {'error': str(data)}
    
    # Convert DataFrame to dict if necessary
    if hasattr(data, 'to_dict'):
        result = {
            'snapshot_list': data.to_dict('records')
        }
    else:
        result = {
            'snapshot_list': data
        }
    
    return result

@mcp.tool()
async def get_cur_kline(symbol: str, ktype: str, count: int = 100) -> Dict[str, Any]:
    """Get current K-line data
    
    Args:
        symbol: Stock code, e.g. "HK.00700", "US.AAPL", "SH.600519"
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
            - SH: Shanghai stocks
            - SZ: Shenzhen stocks
        ktype: K-line type, options:
            - "K_1M": 1 minute
            - "K_5M": 5 minutes
            - "K_15M": 15 minutes
            - "K_30M": 30 minutes
            - "K_60M": 60 minutes
            - "K_DAY": Daily
            - "K_WEEK": Weekly
            - "K_MON": Monthly
            - "K_QUARTER": Quarterly
            - "K_YEAR": Yearly
        count: Number of K-lines to return (default: 100)
            Range: 1-1000
    
    Returns:
        Dict containing K-line data including:
        - kline_list: List of K-line data entries, each containing:
            - code: Stock code
            - kline_type: K-line type
            - update_time: Update time (YYYY-MM-DD HH:mm:ss)
            - open_price: Opening price
            - high_price: Highest price
            - low_price: Lowest price
            - close_price: Closing price
            - volume: Trading volume
            - turnover: Trading amount
            - pe_ratio: Price-to-earnings ratio
            - turnover_rate: Turnover rate
            - timestamp: K-line time
            - kline_status: K-line status (0: Normal)
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_CODE: Invalid stock code format
        - INVALID_SUBTYPE: Invalid K-line type
        - GET_CUR_KLINE_FAILED: Failed to get K-line data
        
    Note:
        - IMPORTANT: Must subscribe to the K-line data first using subscribe() with the corresponding K-line type
        - K-line data contains latest market data
        - Can request multiple stocks at once
        - Different periods have different update frequencies
        - Consider actual needs when selecting stocks and K-line types
        - Handle exceptions properly
    """
    ret, data = quote_ctx.get_cur_kline(
        code=symbol,
        ktype=ktype,
        num=count
    )
    if ret != RET_OK:
        return {'error': str(data)}
    
    # Convert DataFrame to dict if necessary
    if hasattr(data, 'to_dict'):
        result = {
            'kline_list': data.to_dict('records')
        }
    else:
        result = {
            'kline_list': data
        }
    
    return result

@mcp.tool()
async def get_history_kline(symbol: str, ktype: str, start: str, end: str, count: int = 100) -> Dict[str, Any]:
    """Get historical K-line data
    
    Args:
        symbol: Stock code, e.g. "HK.00700", "US.AAPL", "SH.600519"
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
            - SH: Shanghai stocks
            - SZ: Shenzhen stocks
        ktype: K-line type, options:
            - "K_1M": 1 minute
            - "K_3M": 3 minutes
            - "K_5M": 5 minutes
            - "K_15M": 15 minutes
            - "K_30M": 30 minutes
            - "K_60M": 60 minutes
            - "K_DAY": Daily
            - "K_WEEK": Weekly
            - "K_MON": Monthly
        start: Start date in format "YYYY-MM-DD"
        end: End date in format "YYYY-MM-DD"
        count: Number of K-lines to return (default: 100)
            Range: 1-1000
    
    Note:
        - Limited to 30 stocks per 30 days
        - Used quota will be automatically released after 30 days
        - Different K-line types have different update frequencies
        - Historical data availability varies by market and stock
    
    Returns:
        Dict containing K-line data including:
        - code: Stock code
        - kline_type: K-line type
        - time_key: K-line time (YYYY-MM-DD HH:mm:ss)
        - open: Opening price
        - close: Closing price
        - high: Highest price
        - low: Lowest price
        - volume: Trading volume
        - turnover: Trading amount
        - pe_ratio: Price-to-earnings ratio
        - turnover_rate: Turnover rate
        - change_rate: Price change rate
        - last_close: Last closing price
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_CODE: Invalid stock code format
        - INVALID_SUBTYPE: Invalid K-line type
        - GET_HISTORY_KLINE_FAILED: Failed to get historical K-line data
    """
    ret, data, page_req_key = quote_ctx.request_history_kline(
        code=symbol,
        start=start,
        end=end,
        ktype=ktype,
        max_count=count
    )
    
    if ret != RET_OK:
        return {'error': data}
    
    result = data.to_dict()
    
    # If there are more pages, continue fetching
    while page_req_key is not None:
        ret, data, page_req_key = quote_ctx.request_history_kline(
            code=symbol,
            start=start,
            end=end,
            ktype=ktype,
            max_count=count,
            page_req_key=page_req_key
        )
        if ret != RET_OK:
            return {'error': data}
        # Append new data to result
        new_data = data.to_dict()
        for key in result:
            if isinstance(result[key], list):
                result[key].extend(new_data[key])
    
    return result

@mcp.tool()
async def get_rt_data(symbol: str) -> Dict[str, Any]:
    """Get real-time data
    
    Args:
        symbol: Stock code, e.g. "HK.00700", "US.AAPL", "SH.600519"
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
            - SH: Shanghai stocks
            - SZ: Shenzhen stocks
    
    Returns:
        Dict containing real-time data including:
        - rt_data_list: List of real-time data entries, each containing:
            - code: Stock code
            - time: Time (HH:mm:ss)
            - price: Latest price
            - volume: Trading volume
            - turnover: Trading amount
            - avg_price: Average price
            - timestamp: Update time (YYYY-MM-DD HH:mm:ss)
            - rt_data_status: Real-time data status (0: Normal)
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_CODE: Invalid stock code format
        - GET_RT_DATA_FAILED: Failed to get real-time data
        
    Note:
        - IMPORTANT: Must subscribe to RT_DATA first using subscribe()
        - Real-time data is updated frequently
        - Contains latest data only, not historical data
        - Update frequency varies by market and stock
        - Consider using callbacks for real-time processing
    """
    ret, data = quote_ctx.get_rt_data(symbol)
    if ret != RET_OK:
        return {'error': str(data)}
    
    # Convert DataFrame to dict if necessary
    if hasattr(data, 'to_dict'):
        result = {
            'rt_data_list': data.to_dict('records')
        }
    else:
        result = {
            'rt_data_list': data
        }
    
    return result

@mcp.tool()
async def get_ticker(symbol: str) -> Dict[str, Any]:
    """Get ticker data
    
    Args:
        symbol: Stock code, e.g. "HK.00700", "US.AAPL", "SH.600519"
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
            - SH: Shanghai stocks
            - SZ: Shenzhen stocks
    
    Returns:
        Dict containing ticker data including:
        - code: Stock code
        - sequence: Sequence number
        - price: Deal price
        - volume: Deal volume
        - turnover: Deal amount
        - ticker_direction: Ticker direction
            1: Bid order
            2: Ask order
            3: Neutral order
        - ticker_type: Ticker type
            1: Regular trade
            2: Cancel trade
            3: Trading at closing price
            4: Off-exchange trade
            5: After-hours trade
        - timestamp: Deal time (YYYY-MM-DD HH:mm:ss)
        - ticker_status: Ticker status (0: Normal)
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_CODE: Invalid stock code format
        - GET_RT_TICKER_FAILED: Failed to get ticker data
        
    Note:
        - IMPORTANT: Must subscribe to TICKER first using subscribe()
        - Ticker data is updated in real-time
        - High update frequency, large data volume
        - Update frequency varies by market and stock
        - Consider using callbacks for real-time processing
    """
    ret, data = quote_ctx.get_rt_ticker(symbol)
    return handle_return_data(ret, data)

@mcp.tool()
async def get_order_book(symbol: str) -> Dict[str, Any]:
    """Get order book data
    
    Args:
        symbol: Stock code, e.g. "HK.00700", "US.AAPL", "SH.600519"
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
            - SH: Shanghai stocks
            - SZ: Shenzhen stocks
    
    Returns:
        Dict containing order book data including:
        - code: Stock code
        - update_time: Update time (YYYY-MM-DD HH:mm:ss)
        - bid_price: List of bid prices (up to 10 levels)
        - bid_volume: List of bid volumes (up to 10 levels)
        - ask_price: List of ask prices (up to 10 levels)
        - ask_volume: List of ask volumes (up to 10 levels)
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_CODE: Invalid stock code format
        - GET_ORDER_BOOK_FAILED: Failed to get order book data
        
    Note:
        - IMPORTANT: Must subscribe to ORDER_BOOK first using subscribe()
        - Order book data is updated in real-time
        - Contains latest bid/ask information only
        - Number of price levels may vary by market
        - Update frequency varies by market and stock
    """
    ret, data = quote_ctx.get_order_book(symbol)
    return handle_return_data(ret, data)

@mcp.tool()
async def get_broker_queue(symbol: str) -> Dict[str, Any]:
    """Get broker queue data
    
    Args:
        symbol: Stock code, e.g. "HK.00700", "US.AAPL", "SH.600519"
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
            - SH: Shanghai stocks
            - SZ: Shenzhen stocks
    
    Returns:
        Dict containing broker queue data including:
        - code: Stock code
        - update_time: Update time (YYYY-MM-DD HH:mm:ss)
        - bid_broker_id: List of bid broker IDs
        - bid_broker_name: List of bid broker names
        - bid_broker_pos: List of bid broker positions
        - ask_broker_id: List of ask broker IDs
        - ask_broker_name: List of ask broker names
        - ask_broker_pos: List of ask broker positions
        - timestamp: Update timestamp
        - broker_status: Broker queue status (0: Normal)
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_CODE: Invalid stock code format
        - GET_BROKER_QUEUE_FAILED: Failed to get broker queue data
        
    Note:
        - IMPORTANT: Must subscribe to BROKER first using subscribe()
        - Broker queue data is updated in real-time
        - Shows broker information for both bid and ask sides
        - Number of brokers may vary by market
        - Update frequency varies by market and stock
        - Mainly used for displaying broker trading activities
    """
    ret, data = quote_ctx.get_broker_queue(symbol)
    return handle_return_data(ret, data)

@mcp.tool()
async def subscribe(symbols: List[str], sub_types: List[str]) -> Dict[str, Any]:
    """Subscribe to real-time data
    
    Args:
        symbols: List of stock codes, e.g. ["HK.00700", "US.AAPL"]
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
            - SH: Shanghai stocks
            - SZ: Shenzhen stocks
        sub_types: List of subscription types, options:
            - "QUOTE": Basic quote (price, volume, etc.)
            - "ORDER_BOOK": Order book (bid/ask)
            - "TICKER": Ticker (trades)
            - "RT_DATA": Real-time data
            - "BROKER": Broker queue
            - "K_1M": 1-minute K-line
            - "K_3M": 3-minute K-line
            - "K_5M": 5-minute K-line
            - "K_15M": 15-minute K-line
            - "K_30M": 30-minute K-line
            - "K_60M": 60-minute K-line
            - "K_DAY": Daily K-line
            - "K_WEEK": Weekly K-line
            - "K_MON": Monthly K-line
            - "K_QUARTER": Quarterly K-line
            - "K_YEAR": Yearly K-line
    
    Note:
        - Maximum 100 symbols per request
        - Maximum 5 subscription types per request
        - Each socket can subscribe up to 500 symbols
        - Data will be pushed through callbacks
        - Consider unsubscribing when data is no longer needed
    
    Returns:
        Dict containing subscription result:
        - status: "success" or error message
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_CODE: Invalid stock code format
        - INVALID_SUBTYPE: Invalid subscription type
        - SUBSCRIBE_FAILED: Failed to subscribe
    """
    ret, data = quote_ctx.subscribe(symbols, sub_types)
    if ret != RET_OK:
        return {'error': data}
    return {"status": "success"}

@mcp.tool()
async def unsubscribe(symbols: List[str], sub_types: List[str]) -> Dict[str, Any]:
    """Unsubscribe from real-time data
    
    Args:
        symbols: List of stock codes, e.g. ["HK.00700", "US.AAPL"]
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
            - SH: Shanghai stocks
            - SZ: Shenzhen stocks
        sub_types: List of subscription types, options:
            - "QUOTE": Basic quote (price, volume, etc.)
            - "ORDER_BOOK": Order book (bid/ask)
            - "TICKER": Ticker (trades)
            - "RT_DATA": Real-time data
            - "BROKER": Broker queue
            - "K_1M": 1-minute K-line
            - "K_5M": 5-minute K-line
            - "K_15M": 15-minute K-line
            - "K_30M": 30-minute K-line
            - "K_60M": 60-minute K-line
            - "K_DAY": Daily K-line
            - "K_WEEK": Weekly K-line
            - "K_MON": Monthly K-line
            
    Returns:
        Dict containing unsubscription result:
        - status: "success" or error message
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_CODE: Invalid stock code format
        - INVALID_SUBTYPE: Invalid subscription type
        - UNSUBSCRIBE_FAILED: Failed to unsubscribe
    """
    ret, data = quote_ctx.unsubscribe(symbols, sub_types)
    if ret != RET_OK:
        return {'error': data}
    return {"status": "success"}

# Derivatives Tools
@mcp.tool()
async def get_option_chain(symbol: str, start: str, end: str) -> Dict[str, Any]:
    """Get option chain data
    
    Args:
        symbol: Stock code, e.g. "HK.00700", "US.AAPL"
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
        start: Start date in format "YYYY-MM-DD"
        end: End date in format "YYYY-MM-DD"
    
    Returns:
        Dict containing option chain data including:
        - stock_code: Underlying stock code
        - stock_name: Underlying stock name
        - option_list: List of option contracts, each containing:
            - option_code: Option code
            - option_name: Option name
            - option_type: Option type (CALL/PUT)
            - strike_price: Strike price
            - expiry_date: Expiry date
            - last_price: Latest price
            - volume: Trading volume
            - open_interest: Open interest
            - implied_volatility: Implied volatility
            - delta: Delta value
            - gamma: Gamma value
            - theta: Theta value
            - vega: Vega value
            - update_time: Update time
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_MARKET: Invalid market code
        - INVALID_STOCKCODE: Invalid stock code
        - INVALID_EXPIRYDATE: Invalid expiry date
        - GET_OPTION_CHAIN_FAILED: Failed to get option chain
        
    Note:
        - Option chain data is essential for options trading
        - Contains both call and put options
        - Includes Greeks for risk management
        - Data is updated during trading hours
        - Consider using with option expiration dates API
    """
    ret, data = quote_ctx.get_option_chain(code=symbol, start=start, end=end)
    return data.to_dict() if ret == RET_OK else {'error': data}

@mcp.tool()
async def get_option_expiration_date(symbol: str) -> Dict[str, Any]:
    """Get option expiration dates
    
    Args:
        symbol: Stock code, e.g. "HK.00700", "US.AAPL"
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
    
    Returns:
        Dict containing expiration dates:
        - strike_time: List of expiration dates in format "YYYY-MM-DD"
        - option_expiry_info: Additional expiry information
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_MARKET: Invalid market code
        - INVALID_STOCKCODE: Invalid stock code
        - GET_OPTION_EXPIRATION_FAILED: Failed to get expiration dates
        
    Note:
        - Use this API before querying option chain
        - Different stocks may have different expiry dates
        - Expiry dates are typically on monthly/weekly cycles
        - Not all stocks have listed options
    """
    ret, data = quote_ctx.get_option_expiration_date(symbol)
    return data.to_dict() if ret == RET_OK else {'error': data}

@mcp.tool()
async def get_option_condor(symbol: str, expiry: str, strike_price: float) -> Dict[str, Any]:
    """Get option condor strategy data
    
    WARNING: This interface may be deprecated in the latest API documentation (v9.6).
    Please use get_option_chain for option data instead.
    
    Args:
        symbol: Stock code, e.g. "HK.00700", "US.AAPL"
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
        expiry: Option expiration date in format "YYYY-MM-DD"
        strike_price: Strike price of the option
        
    Returns:
        Dict containing condor strategy data including:
        - strategy_name: Strategy name
        - option_list: List of options in the strategy
        - risk_metrics: Risk metrics for the strategy
        - profit_loss: Profit/loss analysis
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_MARKET: Invalid market code
        - INVALID_STOCKCODE: Invalid stock code
        - INVALID_EXPIRYDATE: Invalid expiry date
        - INVALID_STRIKEPRICE: Invalid strike price
        - GET_OPTION_CONDOR_FAILED: Failed to get condor data
        
    Note:
        - Condor is a neutral options trading strategy
        - Involves four different strike prices
        - Limited risk and limited profit potential
        - Best used in low volatility environments
        - This interface may not be available in the latest API version
    """
    ret, data = quote_ctx.get_option_condor(symbol, expiry, strike_price)
    return data.to_dict() if ret == RET_OK else {'error': data}

@mcp.tool()
async def get_option_butterfly(symbol: str, expiry: str, strike_price: float) -> Dict[str, Any]:
    """Get option butterfly strategy data
    
    WARNING: This interface may be deprecated in the latest API documentation (v9.6).
    Please use get_option_chain for option data instead.
    
    Args:
        symbol: Stock code, e.g. "HK.00700", "US.AAPL"
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
        expiry: Option expiration date in format "YYYY-MM-DD"
        strike_price: Strike price of the option
        
    Returns:
        Dict containing butterfly strategy data including:
        - strategy_name: Strategy name
        - option_list: List of options in the strategy
        - risk_metrics: Risk metrics for the strategy
        - profit_loss: Profit/loss analysis
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_MARKET: Invalid market code
        - INVALID_STOCKCODE: Invalid stock code
        - INVALID_EXPIRYDATE: Invalid expiry date
        - INVALID_STRIKEPRICE: Invalid strike price
        - GET_OPTION_BUTTERFLY_FAILED: Failed to get butterfly data
        
    Note:
        - Butterfly is a neutral options trading strategy
        - Involves three different strike prices
        - Limited risk and limited profit potential
        - Maximum profit at middle strike price
        - Best used when expecting low volatility
        - This interface may not be available in the latest API version
    """
    ret, data = quote_ctx.get_option_butterfly(symbol, expiry, strike_price)
    return data.to_dict() if ret == RET_OK else {'error': data}

# Account Query Tools
@mcp.tool()
async def get_account_list(ctx: Context[ServerSession, None] = None) -> Dict[str, Any]:
    """Get trading account list
    
    Returns:
        Dict containing account list information including:
        - acc_list: List of accounts, each containing:
            - acc_id: Account ID
            - trd_env: Trading environment (SIMULATE/REAL)
            - acc_type: Account type
            - card_num: Card number
            - security_firm: Security firm
            - trd_market: Trading market (HK/US/CN)
            - acc_state: Account state
            - acc_name: Account name
            
    Raises:
        - Failed to initialize trade connection
        - Failed to get account list
        
    Note:
        - Requires trade connection to be initialized
        - Returns all trading accounts available for the user
        - Different accounts may have different trading permissions
        - Account list includes both simulated and real trading accounts
    """
    safe_log("info", "Attempting to get account list", ctx)

    if not init_trade_connection():
        error_msg = 'Failed to initialize trade connection'
        safe_log("error", error_msg, ctx)
        return {'error': error_msg}

    try:
        ret, data = trade_ctx.get_acc_list()
        result = handle_return_data(ret, data)

        if 'error' not in result:
            safe_log("info", "Successfully retrieved account list", ctx)
        else:
            safe_log("error", f"Failed to get account list: {result['error']}", ctx)

        return result
    except Exception as e:
        error_msg = f"Exception in get_account_list: {str(e)}"
        safe_log("error", error_msg, ctx)
        return {'error': error_msg}

@mcp.tool()
async def get_funds() -> Dict[str, Any]:
    """Get account funds information
    
    Returns:
        Dict containing account funds information including:
        - total_assets: Total assets
        - cash: Available cash
        - market_val: Market value of positions
        - power: Trading power
        - max_power_short: Maximum short trading power
        - net_cash_power: Net cash power
        - long_mv: Long position market value
        - short_mv: Short position market value
        - pending_asset: Pending assets
        - currency: Currency code
        
    Raises:
        - Failed to initialize trade connection
        - Failed to get account funds
        
    Note:
        - Requires trade connection to be initialized
        - Returns real-time account information
        - Data format may vary by market and account type
    """
    if not init_trade_connection():
        return {'error': 'Failed to initialize trade connection'}
    try:
        ret, data = trade_ctx.accinfo_query()
        if ret != RET_OK:
            return {'error': str(data)}
        
        if data is None or data.empty:
            return {'error': 'No account information available'}
            
        return handle_return_data(ret, data)
    except Exception as e:
        return {'error': f'Failed to get account funds: {str(e)}'}

@mcp.tool()
async def get_positions() -> Dict[str, Any]:
    """Get account positions list
    
    Returns:
        Dict containing position list information including:
        - code: Stock code
        - stock_name: Stock name
        - qty: Position quantity
        - can_sell_qty: Sellable quantity
        - cost_price: Average cost price
        - cost_price_valid: Whether cost price is valid
        - market_val: Market value
        - nominal_price: Nominal price
        - pl_ratio: Profit/loss ratio
        - pl_ratio_valid: Whether P/L ratio is valid
        - pl_val: Profit/loss value
        - pl_val_valid: Whether P/L value is valid
        - today_buy_val: Today's buy value
        - today_buy_qty: Today's buy quantity
        - today_sell_val: Today's sell value
        - today_sell_qty: Today's sell quantity
        
    Raises:
        - Failed to initialize trade connection
        - Failed to get positions
        
    Note:
        - Requires trade connection to be initialized
        - Returns all positions in the account
        - Includes both long and short positions
    """
    if not init_trade_connection():
        return {'error': 'Failed to initialize trade connection'}
    ret, data = trade_ctx.position_list_query()
    return handle_return_data(ret, data)

@mcp.tool()
async def get_max_power() -> Dict[str, Any]:
    """Get maximum tradable quantity for the account
    
    Args:
        symbol: Optional stock code. If provided, returns max tradable quantity for that stock.
            If not provided, returns general trading power information.
            Format: "market.code", e.g. "HK.00700", "US.AAPL"
    
    Returns:
        Dict containing maximum trading power information including:
        - max_cash_buy: Maximum cash buy quantity
        - max_cash_and_margin_buy: Maximum cash + margin buy quantity
        - max_position_sell: Maximum position sell quantity
        - max_sell_short: Maximum short sell quantity
        - max_buy_back: Maximum buy back quantity
        - net_cash_power: Net cash power
        - long_mv: Long position market value
        - short_mv: Short position market value
        
    Raises:
        - Failed to initialize trade connection
        - Failed to get maximum trading power
        
    Note:
        - Requires trade connection to be initialized
        - If symbol is provided, calculates max tradable quantity for that specific stock
        - Takes into account margin requirements, available cash, and position limits
    """
    if not init_trade_connection():
        return {'error': 'Failed to initialize trade connection'}
    ret, data = trade_ctx.get_max_power()
    return handle_return_data(ret, data)

@mcp.tool()
async def get_margin_ratio(symbol: str) -> Dict[str, Any]:
    """Get margin trading data for a security
    
    Args:
        symbol: Stock code in format "market.code", e.g. "HK.00700", "US.AAPL"
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
            - SH: Shanghai stocks
            - SZ: Shenzhen stocks
    
    Returns:
        Dict containing margin trading data including:
        - financing_ratio: Financing ratio
        - margin_ratio: Margin ratio
        - financing_cash: Available financing cash
        - collateral_ratio: Collateral ratio
        - available_margin: Available margin
        - margin_call_price: Margin call price
        - forced_liquidation_price: Forced liquidation price
        
    Raises:
        - Failed to initialize trade connection
        - INVALID_PARAM: Invalid parameter
        - INVALID_CODE: Invalid stock code format
        - GET_MARGIN_RATIO_FAILED: Failed to get margin ratio
        
    Note:
        - Requires trade connection to be initialized
        - Only available for margin trading enabled accounts
        - Data may vary by market and security type
    """
    if not init_trade_connection():
        return {'error': 'Failed to initialize trade connection'}
    ret, data = trade_ctx.get_margin_ratio(symbol)
    return handle_return_data(ret, data)

@mcp.tool()
async def unlock_trade(password: str, is_unlock: bool = True) -> Dict[str, Any]:
    """Unlock or lock trading
    
    Args:
        password: Trading password for unlocking
        is_unlock: True to unlock trading, False to lock trading (default: True)
    
    Returns:
        Dict containing unlock result:
        - status: "success" or error message
        
    Raises:
        - Failed to initialize trade connection
        - INVALID_PASSWORD: Invalid password
        - UNLOCK_TRADE_FAILED: Failed to unlock/lock trading
        
    Note:
        - Requires trade connection to be initialized
        - Real trading accounts require unlocking before placing orders
        - Simulated accounts do not require unlocking
        - Password is required for real trading accounts
        - Locking trading prevents accidental order placement
    """
    if not init_trade_connection():
        return {'error': 'Failed to initialize trade connection'}
    try:
        ret, data = trade_ctx.unlock_trade(password, is_unlock)
        if ret != RET_OK:
            return {'error': str(data)}
        return {'status': 'success'}
    except Exception as e:
        return {'error': f'Failed to unlock/lock trading: {str(e)}'}

@mcp.tool()
async def get_acc_cash_flow(start: str, end: str, market: str = None) -> Dict[str, Any]:
    """Get account cash flow summary
    
    Args:
        start: Start date in format "YYYY-MM-DD"
        end: End date in format "YYYY-MM-DD"
        market: Optional market code. If not provided, returns cash flow for all markets.
            Options:
            - "HK": Hong Kong market
            - "US": US market
            - "SH": Shanghai market
            - "SZ": Shenzhen market
    
    Returns:
        Dict containing cash flow summary including:
        - flow_list: List of cash flow entries, each containing:
            - date: Transaction date
            - time: Transaction time
            - type: Transaction type
            - amount: Transaction amount
            - currency: Currency code
            - balance: Account balance after transaction
            - remark: Transaction remark
            
    Raises:
        - Failed to initialize trade connection
        - INVALID_PARAM: Invalid parameter
        - INVALID_DATE: Invalid date format
        - GET_ACC_CASH_FLOW_FAILED: Failed to get cash flow
        
    Note:
        - Requires trade connection to be initialized
        - Minimum API version required: 9.1.5108
        - Returns cash flow transactions within the specified date range
        - Includes deposits, withdrawals, dividends, fees, etc.
        - Useful for account reconciliation and analysis
    """
    if not init_trade_connection():
        return {'error': 'Failed to initialize trade connection'}
    try:
        # Check if the method exists (for older API versions)
        if not hasattr(trade_ctx, 'get_acc_cash_flow'):
            return {'error': 'get_acc_cash_flow is not available. Minimum API version required: 9.1.5108'}
        
        if market:
            ret, data = trade_ctx.get_acc_cash_flow(start=start, end=end, market=market)
        else:
            ret, data = trade_ctx.get_acc_cash_flow(start=start, end=end)
        
        if ret != RET_OK:
            return {'error': str(data)}
        
        return handle_return_data(ret, data)
    except Exception as e:
        return {'error': f'Failed to get account cash flow: {str(e)}'}

# Market Information Tools
@mcp.tool()
async def get_market_state(market: str) -> Dict[str, Any]:
    """Get market state
    
    Args:
        market: Market code, options:
            - "HK": Hong Kong market (includes pre-market, continuous trading, afternoon, closing auction)
            - "US": US market (includes pre-market, continuous trading, after-hours)
            - "SH": Shanghai market (includes pre-opening, morning, afternoon, closing auction)
            - "SZ": Shenzhen market (includes pre-opening, morning, afternoon, closing auction)
    
    Returns:
        Dict containing market state information including:
        - market: Market code
        - market_state: Market state code
            - NONE: Market not available
            - AUCTION: Auction period
            - WAITING_OPEN: Waiting for market open
            - MORNING: Morning session
            - REST: Lunch break
            - AFTERNOON: Afternoon session
            - CLOSED: Market closed
            - PRE_MARKET_BEGIN: Pre-market begin
            - PRE_MARKET_END: Pre-market end
            - AFTER_HOURS_BEGIN: After-hours begin
            - AFTER_HOURS_END: After-hours end
        - market_state_desc: Description of market state
        - update_time: Update time (YYYY-MM-DD HH:mm:ss)
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_MARKET: Invalid market code
        - GET_MARKET_STATE_FAILED: Failed to get market state
        
    Note:
        - Market state is updated in real-time
        - Different markets have different trading hours
        - Consider timezone differences
        - Market state affects trading operations
        - Recommended to check state before trading
    """
    ret, data = quote_ctx.get_market_state(market)
    return data.to_dict() if ret == RET_OK else {'error': data}

@mcp.tool()
async def get_stock_basicinfo(stock_code: str, market: str = None) -> Dict[str, Any]:
    """Get stock basic information
    
    Args:
        stock_code: Stock code in format "market.code", e.g. "HK.00700", "US.AAPL", "SH.600519"
            Format: {market}.{code}
            - HK: Hong Kong stocks
            - US: US stocks
            - SH: Shanghai stocks
            - SZ: Shenzhen stocks
        market: Optional market code. If not provided, will be parsed from stock_code
            Options:
            - "HK": Hong Kong market
            - "US": US market
            - "SH": Shanghai market
            - "SZ": Shenzhen market
    
    Returns:
        Dict containing stock basic information including:
        - stock_code: Stock code
        - stock_name: Stock name
        - market: Market code
        - stock_type: Stock type (e.g., "STOCK", "ETF", "WARRANT")
        - stock_child_type: Stock subtype (e.g., "MAIN_BOARD", "GEM")
        - list_time: Listing date
        - delist_time: Delisting date (if applicable)
        - lot_size: Lot size
        - stock_owner: Company name
        - issue_price: IPO price
        - issue_size: IPO size
        - net_profit: Net profit
        - net_profit_growth: Net profit growth rate
        - revenue: Revenue
        - revenue_growth: Revenue growth rate
        - eps: Earnings per share
        - pe_ratio: Price-to-earnings ratio
        - pb_ratio: Price-to-book ratio
        - dividend_ratio: Dividend ratio
        - stock_derivatives: List of related derivatives
        
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_MARKET: Invalid market code
        - INVALID_STOCKCODE: Invalid stock code
        - GET_STOCK_BASICINFO_FAILED: Failed to get stock information
        
    Note:
        - Contains static information about the security
        - Financial data may be delayed
        - Some fields may be empty for certain security types
        - Important for fundamental analysis
    """
    if market:
        ret, data = quote_ctx.get_stock_basicinfo(stock_code=stock_code, market=market)
    else:
        ret, data = quote_ctx.get_stock_basicinfo(stock_code=stock_code)
    return data.to_dict() if ret == RET_OK else {'error': data}

@mcp.tool()
async def get_stock_list(market: str) -> Dict[str, Any]:
    """Get stock list
    
    Args:
        market: Market code, options:
            - "HK": Hong Kong market
            - "US": US market
            - "SH": Shanghai market
            - "SZ": Shenzhen market
            
    Returns:
        Dict containing list of stocks:
        - stock_list: List of stocks, each containing:
            - code: Stock code
            - name: Stock name
            - market: Market code
            - lot_size: Lot size
            - stock_type: Stock type
            - list_time: Listing date
            - delist_time: Delisting date (if applicable)
            - status: Stock status (1: Listed, 0: Delisted)
            
    Raises:
        - INVALID_PARAM: Invalid parameter
        - INVALID_MARKET: Invalid market code
        - GET_STOCK_LIST_FAILED: Failed to get stock list
        
    Note:
        - Returns all stocks in the specified market
        - Includes stocks, ETFs, warrants, etc.
        - Updated daily
        - Useful for market analysis and monitoring
        - Consider caching results for better performance
    """
    ret, data = quote_ctx.get_stock_list(market)
    return data.to_dict() if ret == RET_OK else {'error': data}

# ---------------------------------------------------------------------------
# Sector / Plate Tools
# ---------------------------------------------------------------------------

@mcp.tool()
async def get_plate_list(market: str, plate_class: str = "ALL") -> Dict[str, Any]:
    """Get list of all sectors/plates in a market

    Args:
        market: Market code, options:
            - "HK": Hong Kong market
            - "US": US market
            - "SH": Shanghai market
            - "SZ": Shenzhen market
        plate_class: Plate classification, options:
            - "ALL": All plates (default)
            - "INDUSTRY": Industry plates
            - "CONCEPT": Concept/thematic plates
            - "REGION": Region plates

    Returns:
        Dict containing plate list:
        - plate_list: List of plates, each containing:
            - code: Plate code (e.g. "HK.BK1001")
            - plate_name: Plate name
            - plate_type: Plate type
            - stock_count: Number of stocks in plate
    """
    plate_class_map = {
        "ALL": Plate.ALL,
        "INDUSTRY": Plate.INDUSTRY,
        "CONCEPT": Plate.CONCEPT,
        "REGION": Plate.REGION,
    }
    pc = plate_class_map.get(plate_class.upper(), Plate.ALL)
    ret, data = quote_ctx.get_plate_list(market, pc)
    if ret != RET_OK:
        return {'error': str(data)}
    if hasattr(data, 'to_dict'):
        return {'plate_list': data.to_dict('records')}
    return {'plate_list': data}


@mcp.tool()
async def get_plate_stock(plate_code: str) -> Dict[str, Any]:
    """Get constituent stocks of a sector/plate

    Args:
        plate_code: Plate code, e.g. "HK.BK1001", "HK.BK1910"
            Use get_plate_list to discover available plate codes.

    Returns:
        Dict containing stock list in the plate:
        - stock_list: List of stocks, each containing:
            - code: Stock code
            - stock_name: Stock name
            - lot_size: Lot size
            - stock_type: Stock type
    """
    ret, data = quote_ctx.get_plate_stock(plate_code)
    if ret != RET_OK:
        return {'error': str(data)}
    if hasattr(data, 'to_dict'):
        return {'stock_list': data.to_dict('records')}
    return {'stock_list': data}


@mcp.tool()
async def get_owner_plate(symbols: List[str], plate_class: str = "ALL") -> Dict[str, Any]:
    """Get the sectors/plates that stocks belong to

    Args:
        symbols: List of stock codes, e.g. ["HK.00700", "HK.09988"]
        plate_class: Plate classification, options:
            - "ALL": All plates (default)
            - "INDUSTRY": Industry plates only
            - "CONCEPT": Concept plates only
            - "REGION": Region plates only

    Returns:
        Dict containing plate membership for each stock:
        - owner_plate_list: List of entries, each containing:
            - code: Stock code
            - plate_code: Plate code
            - plate_name: Plate name
            - plate_type: Plate type (INDUSTRY/CONCEPT/REGION)
    """
    plate_class_map = {
        "ALL": Plate.ALL,
        "INDUSTRY": Plate.INDUSTRY,
        "CONCEPT": Plate.CONCEPT,
        "REGION": Plate.REGION,
    }
    pc = plate_class_map.get(plate_class.upper(), Plate.ALL)
    ret, data = quote_ctx.get_owner_plate(symbols, pc)
    if ret != RET_OK:
        return {'error': str(data)}
    if hasattr(data, 'to_dict'):
        return {'owner_plate_list': data.to_dict('records')}
    return {'owner_plate_list': data}


# ---------------------------------------------------------------------------
# Capital Flow Tools
# ---------------------------------------------------------------------------

@mcp.tool()
async def get_capital_flow(symbol: str) -> Dict[str, Any]:
    """Get capital flow data for a stock — shows main force vs retail investor behavior

    This is essential for understanding smart money movement and market sentiment.

    Args:
        symbol: Stock code, e.g. "HK.00700", "US.AAPL"
            Format: {market}.{code}

    Returns:
        Dict containing capital flow data including:
        - capital_flow_list: List of flow entries with:
            - in_flow: Total inflow amount
            - main_in_flow: Main force (institutional) inflow
            - main_out_flow: Main force outflow
            - retail_in_flow: Retail investor inflow
            - retail_out_flow: Retail investor outflow
            - super_in_flow: Super large order inflow
            - super_out_flow: Super large order outflow
            - big_in_flow: Large order inflow
            - big_out_flow: Large order outflow
            - mid_in_flow: Medium order inflow
            - mid_out_flow: Medium order outflow
            - small_in_flow: Small order inflow
            - small_out_flow: Small order outflow
            - update_time: Data update time

    Note:
        - Main force flow indicates institutional investor behavior
        - Divergence between main force and retail often signals trend changes
        - Large persistent main force inflow is typically bullish
    """
    ret, data = quote_ctx.get_capital_flow([symbol])
    if ret != RET_OK:
        return {'error': str(data)}
    if hasattr(data, 'to_dict'):
        return {'capital_flow_list': data.to_dict('records')}
    return {'capital_flow_list': data}


@mcp.tool()
async def get_capital_distribution(symbol: str) -> Dict[str, Any]:
    """Get capital distribution by order size for a stock

    Shows how capital is distributed across different order sizes,
    useful for detecting institutional accumulation or distribution.

    Args:
        symbol: Stock code, e.g. "HK.00700", "US.AAPL"
            Format: {market}.{code}

    Returns:
        Dict containing capital distribution data including:
        - capital_distribution_list: List containing:
            - capital_super: Super large order capital (typically institutional)
            - capital_big: Large order capital
            - capital_mid: Medium order capital
            - capital_small: Small order capital (typically retail)
            - update_time: Data update time
    """
    ret, data = quote_ctx.get_capital_distribution([symbol])
    if ret != RET_OK:
        return {'error': str(data)}
    if hasattr(data, 'to_dict'):
        return {'capital_distribution_list': data.to_dict('records')}
    return {'capital_distribution_list': data}


# ---------------------------------------------------------------------------
# Technical Analysis Tool (composite — uses analysis.py)
# ---------------------------------------------------------------------------

@mcp.tool()
async def technical_analysis(symbol: str, period: str = "K_DAY", count: int = 120) -> Dict[str, Any]:
    """Perform comprehensive technical analysis on a stock or index

    Internally fetches K-line data and computes all major technical indicators:
    MA (5/10/20/60), RSI(14), MACD(12,26,9), Bollinger Bands(20,2),
    KDJ(9,3,3), Volume analysis, Pivot support/resistance levels,
    and a composite sentiment score.

    This tool returns pre-computed analysis results with Chinese signal
    interpretations — the AI should use these to form investment opinions
    rather than attempting to calculate indicators manually.

    Args:
        symbol: Stock code or index code, e.g. "HK.00700", "HK.800000", "US.SPY"
            Format: {market}.{code}
        period: K-line period for analysis, options:
            - "K_DAY": Daily (default, recommended for most analysis)
            - "K_WEEK": Weekly (for medium-term trend)
            - "K_60M": 60-minute (for short-term/intraday)
        count: Number of K-line periods to fetch (default: 120)
            More data gives more reliable indicator readings.
            Minimum 30 periods required.

    Returns:
        Dict containing comprehensive technical analysis:
        - symbol: Stock code analyzed
        - period: K-line period used
        - data_points: Number of data points analyzed
        - date_range: Date range of the analysis
        - price: Current price info (current, change, change_pct, OHLCV)
        - moving_averages: MA5/10/20/60 values + trend signals
        - rsi: RSI(14) value + overbought/oversold signal
        - macd: MACD line, signal line, histogram + golden/death cross signals
        - bollinger_bands: Upper/middle/lower bands + bandwidth + position signal
        - kdj: K/D/J values + signals
        - volume: Volume ratio, trend, interpretation
        - support_resistance: Pivot point S1/S2/S3 and R1/R2/R3 levels
        - sentiment: Composite score (-100 to +100) + interpretation

    Note:
        - Consumes historical K-line API quota (30 stocks per 30 days)
        - For indices (e.g. HK.800000), some fields may differ
        - Sentiment score combines all indicators into a single -100 to +100 reading
    """
    from futu_stock_mcp_server.analysis import compute_technical_summary

    end_date = datetime.now().strftime('%Y-%m-%d')
    if period == "K_WEEK":
        start_date = (datetime.now() - timedelta(weeks=count * 2)).strftime('%Y-%m-%d')
    elif period in ("K_60M", "K_30M", "K_15M"):
        start_date = (datetime.now() - timedelta(days=count)).strftime('%Y-%m-%d')
    else:
        start_date = (datetime.now() - timedelta(days=int(count * 1.8))).strftime('%Y-%m-%d')

    ret, data, _ = quote_ctx.request_history_kline(
        code=symbol, start=start_date, end=end_date,
        ktype=period, max_count=count,
    )

    if ret != RET_OK:
        return {'error': f'Failed to get K-line data: {data}'}

    kline_data = data.to_dict('records') if hasattr(data, 'to_dict') else data
    if not kline_data or len(kline_data) < 30:
        return {'error': f'Insufficient K-line data: got {len(kline_data) if kline_data else 0} periods, need at least 30'}

    summary = compute_technical_summary(kline_data)
    summary['symbol'] = symbol
    summary['period'] = period
    summary['data_points'] = len(kline_data)
    summary['date_range'] = f"{kline_data[0].get('time_key', 'N/A')} to {kline_data[-1].get('time_key', 'N/A')}"

    return summary


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

@mcp.prompt()
async def market_analysis(symbol: str) -> str:
    """Create a market analysis prompt"""
    return f"Please analyze the market data for {symbol}"

@mcp.prompt()
async def option_strategy(symbol: str, expiry: str) -> str:
    """Create an option strategy analysis prompt"""
    return f"Please analyze option strategies for {symbol} expiring on {expiry}"


@mcp.prompt()
async def morning_briefing(market: str = "HK") -> str:
    """Generate a comprehensive pre-market morning briefing

    This prompt guides the AI through a systematic pre-market analysis workflow,
    producing a professional morning briefing that helps investors understand
    market sentiment, sector dynamics, capital flows, and key technical levels.

    Args:
        market: Primary market to analyze. Options: "HK", "US", "SH"
    """
    market_configs = {
        "HK": {
            "name": "港股",
            "indices": "HK.800000 (恒生指数)",
            "ref_indices": "US.SPY (标普500 ETF), US.QQQ (纳斯达克100 ETF)",
            "bellwethers": "HK.00700 (腾讯), HK.09988 (阿里巴巴), HK.03690 (美团), HK.09888 (百度), HK.01810 (小米)",
            "plate_market": "HK",
        },
        "US": {
            "name": "美股",
            "indices": "US.SPY (标普500), US.QQQ (纳斯达克100), US.DIA (道琼斯)",
            "ref_indices": "HK.800000 (恒生指数)",
            "bellwethers": "US.AAPL (苹果), US.MSFT (微软), US.NVDA (英伟达), US.GOOGL (谷歌), US.AMZN (亚马逊)",
            "plate_market": "US",
        },
        "SH": {
            "name": "A股",
            "indices": "SH.000001 (上证指数)",
            "ref_indices": "SZ.399001 (深证成指), SZ.399006 (创业板指), HK.800000 (恒生指数)",
            "bellwethers": "SH.600519 (贵州茅台), SH.601318 (中国平安), SZ.000858 (五粮液), SZ.300750 (宁德时代)",
            "plate_market": "SH",
        },
    }

    cfg = market_configs.get(market.upper(), market_configs["HK"])

    return f"""你是一位资深的投资策略分析师。现在请生成一份专业的{cfg['name']}盘前晨报。
请严格按照以下步骤，依次调用工具获取数据，然后基于数据进行深度分析。

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
 第一步：全球市场脉搏
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

调用 get_stock_quote 获取以下标的的最新报价：
- 主指数: {cfg['indices']}
- 参考指数: {cfg['ref_indices']}

分析要点：
- 各市场涨跌幅和收盘位置
- 隔夜外围市场对{cfg['name']}的指引意义
- 是否存在跨市场联动或背离信号

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
 第二步：技术面核心分析
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

对主要指数和代表性个股调用 technical_analysis 工具：
- 指数: {cfg['indices']}
- 风向标个股(选2-3只): {cfg['bellwethers']}

重点关注：
- 趋势方向（均线排列：多头/空头/交织）
- 动能状态（MACD柱状图方向，是否出现金叉/死叉）
- 超买超卖（RSI是否进入极端区域）
- 波动状态（布林带带宽是收窄还是扩张）
- 关键支撑位和阻力位
- 综合情绪评分（-100到+100）

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
 第三步：板块轮动观察
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

调用 get_plate_list(market="{cfg['plate_market']}", plate_class="INDUSTRY")
获取行业板块列表。

分析要点：
- 识别当前市场热点板块（资金集中的方向）
- 识别冷门/回避板块
- 是否出现板块轮动的迹象（上期强势板块是否转弱？）
- 行业板块的周期位置判断

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
 第四步：资金流向感知
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

对风向标个股调用 get_capital_flow：
{cfg['bellwethers']}

分析要点：
- 主力资金（机构）vs 散户资金的方向是否一致？
- 是否出现主力持续流入/流出的趋势？
- 超大单和大单的方向（代表机构态度）
- 资金面是否支持当前的价格趋势？

同时调用 get_capital_distribution 观察资金分布结构：
- 各级别订单的资金占比
- 机构资金是在吸筹还是派发？

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
 第五步：热门异动扫描
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

调用 get_stock_filter 筛选异动个股（可选）：
- 量比显著放大的个股
- 涨幅/跌幅居前的个股
- 关注异动背后可能的原因

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
 第六步：生成晨报
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

综合以上所有分析数据，请生成以下结构的晨报：

# {cfg['name']}盘前晨报 | [今日日期]

## 一句话看市场
> [用一句精炼的话概括市场当前的核心状态，
> 例如："恒指在20日均线处获得支撑反弹，但缩量格局未改，
> 短线或延续区间震荡，关注能否放量突破上方阻力"]

## 全球市场回顾
| 市场 | 最新点位/价格 | 涨跌幅 | 要点 |
|------|-------------|--------|------|
| ... | ... | ... | ... |

[简要分析跨市场联动关系]

## 情绪温度计
- **综合情绪评分**: XX / 100 [基于 technical_analysis 的 sentiment.score]
- **趋势方向**: [看多/中性/看空] — [原因]
- **波动状态**: [低波/正常/高波] — [基于布林带带宽]
- **量能状态**: [缩量/正常/放量] — [基于量比]
- **动能方向**: [增强/减弱/转折] — [基于MACD柱状图]

## 技术面要点
- **关键阻力位**: [价位] — [来源说明]
- **关键支撑位**: [价位] — [来源说明]
- **均线系统**: [多头/空头/交织排列]
- **RSI**: [数值] — [超买/超卖/中性]
- **MACD**: [金叉/死叉/柱状图方向]
- **KDJ**: [信号描述]

## 板块观察
### 强势方向
[列出2-3个强势板块及逻辑]

### 弱势回避
[列出2-3个弱势板块及原因]

### 轮动信号
[板块轮动判断]

## 资金动向
### 主力资金
[机构资金整体流向分析]

### 资金分歧
[主力与散户是否存在分歧？分歧意味着什么？]

## 今日策略建议
- **市场判断**: [对今日市场的整体预期，不要模棱两可]
- **操作风格**: [激进/稳健/防守]
- **关注方向**: [具体的板块或个股方向]
- **风险提示**: [今日需要特别警惕的风险]

---
*注：以上分析基于技术面和资金面数据，不构成投资建议。
市场有风险，投资需谨慎。*

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
 分析原则（务必遵守）
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

1. 所有结论必须基于数据，引用具体数值
2. 不做含糊表述——如果看多就说看多，看空就说看空，给出理由
3. 技术指标出现矛盾时，明确指出分歧并分析哪个信号更可靠
4. 风险提示不可省略，要具体而非泛泛而谈
5. 语言要专业简练，像Bloomberg晨报一样有信息密度
6. 不要用"可能""也许""大概"等模糊词，用"偏向""倾向""大概率"等分析性表述
"""

@mcp.tool()
async def get_stock_filter(base_filters: List[Dict[str, Any]] = None, 
                         accumulate_filters: List[Dict[str, Any]] = None,
                         financial_filters: List[Dict[str, Any]] = None,
                         market: str = None,
                         page: int = 1,
                         page_size: int = 200) -> Dict[str, Any]:
    """Get filtered stock list based on conditions
    
    Args:
        base_filters: List of base filters with structure:
            {
                "field_name": int,  # StockField enum value
                "filter_min": float,  # Optional minimum value
                "filter_max": float,  # Optional maximum value
                "is_no_filter": bool,  # Optional, whether to skip filtering
                "sort_dir": int  # Optional, sort direction (0: No sort, 1: Ascending, 2: Descending)
            }
        accumulate_filters: List of accumulate filters with structure:
            {
                "field_name": int,  # AccumulateField enum value
                "filter_min": float,
                "filter_max": float,
                "is_no_filter": bool,
                "sort_dir": int,  # 0: No sort, 1: Ascending, 2: Descending
                "days": int  # Required, number of days to accumulate
            }
        financial_filters: List of financial filters with structure:
            {
                "field_name": int,  # FinancialField enum value
                "filter_min": float,
                "filter_max": float,
                "is_no_filter": bool,
                "sort_dir": int,  # 0: No sort, 1: Ascending, 2: Descending
                "quarter": int  # Required, financial quarter
            }
        market: Market code, options:
            - "HK.Motherboard": Hong Kong Main Board
            - "HK.GEM": Hong Kong GEM
            - "HK.BK1911": H-Share Main Board
            - "HK.BK1912": H-Share GEM
            - "US.NYSE": NYSE
            - "US.AMEX": AMEX
            - "US.NASDAQ": NASDAQ
            - "SH.3000000": Shanghai Main Board
            - "SZ.3000001": Shenzhen Main Board
            - "SZ.3000004": Shenzhen ChiNext
        page: Page number, starting from 1 (default: 1)
        page_size: Number of results per page, max 200 (default: 200)
    """
    # Create filter request
    req = {
        "begin": (page - 1) * page_size,
        "num": page_size
    }
    
    # Add market filter if specified
    if market:
        req["plate"] = {"plate_code": market}
    
    # Add base filters
    if base_filters:
        req["baseFilterList"] = []
        for f in base_filters:
            filter_item = {"fieldName": f["field_name"]}
            if "filter_min" in f:
                filter_item["filterMin"] = f["filter_min"]
            if "filter_max" in f:
                filter_item["filterMax"] = f["filter_max"]
            if "is_no_filter" in f:
                filter_item["isNoFilter"] = f["is_no_filter"]
            if "sort_dir" in f:
                filter_item["sortDir"] = f["sort_dir"]
            req["baseFilterList"].append(filter_item)
    
    # Add accumulate filters
    if accumulate_filters:
        req["accumulateFilterList"] = []
        for f in accumulate_filters:
            filter_item = {
                "fieldName": f["field_name"],
                "days": f["days"]
            }
            if "filter_min" in f:
                filter_item["filterMin"] = f["filter_min"]
            if "filter_max" in f:
                filter_item["filterMax"] = f["filter_max"]
            if "is_no_filter" in f:
                filter_item["isNoFilter"] = f["is_no_filter"]
            if "sort_dir" in f:
                filter_item["sortDir"] = f["sort_dir"]
            req["accumulateFilterList"].append(filter_item)
    
    # Add financial filters
    if financial_filters:
        req["financialFilterList"] = []
        for f in financial_filters:
            filter_item = {
                "fieldName": f["field_name"],
                "quarter": f["quarter"]
            }
            if "filter_min" in f:
                filter_item["filterMin"] = f["filter_min"]
            if "filter_max" in f:
                filter_item["filterMax"] = f["filter_max"]
            if "is_no_filter" in f:
                filter_item["isNoFilter"] = f["is_no_filter"]
            if "sort_dir" in f:
                filter_item["sortDir"] = f["sort_dir"]
            req["financialFilterList"].append(filter_item)

    ret, data = quote_ctx.get_stock_filter(req)
    return data.to_dict() if ret == RET_OK else {'error': data}

@mcp.tool()
async def get_current_time() -> Dict[str, Any]:
    """Get current time information
    
    Returns:
        Dict containing time information including:
        - timestamp: Unix timestamp in seconds
        - datetime: Formatted datetime string (YYYY-MM-DD HH:mm:ss)
        - date: Date string (YYYY-MM-DD)
        - time: Time string (HH:mm:ss)
        - timezone: Local timezone name
    """
    now = datetime.now()
    return {
        'timestamp': int(now.timestamp()),
        'datetime': now.strftime('%Y-%m-%d %H:%M:%S'),
        'date': now.strftime('%Y-%m-%d'),
        'time': now.strftime('%H:%M:%S'),
        'timezone': datetime.now().astimezone().tzname()
    }

def main():
    """Main entry point for the futu-mcp-server command."""
    # Parse command line arguments first
    parser = argparse.ArgumentParser(
        description="Futu Stock MCP Server - A Model Context Protocol server for accessing Futu OpenAPI functionality",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  futu-mcp-server                                    # Start the MCP server with default settings
  futu-mcp-server --host 192.168.1.100 --port 11111 # Connect to remote OpenD
  futu-mcp-server --help                            # Show this help message

Arguments:
  --host                            # Futu OpenD host (default: 127.0.0.1)
  --port                            # Futu OpenD port (default: 11111)

Environment Variables:
  FUTU_ENABLE_TRADING               # Enable trading features (default: 0)
  FUTU_TRADE_ENV                    # Trading environment: SIMULATE or REAL (default: SIMULATE)
  FUTU_SECURITY_FIRM                # Security firm: FUTUSECURITIES or FUTUINC (default: FUTUSECURITIES)
  FUTU_TRD_MARKET                   # Trading market: HK or US (default: HK)
  FUTU_DEBUG_MODE                   # Enable debug logging (default: 0)
        """
    )
    
    parser.add_argument(
        '--host',
        default='127.0.0.1',
        help='Futu OpenD host address (default: 127.0.0.1)'
    )

    parser.add_argument(
        '--port',
        type=int,
        default=11111,
        help='Futu OpenD port number (default: 11111)'
    )

    parser.add_argument(
        '--version', 
        action='version', 
        version='futu-stock-mcp-server 0.1.3'
    )
    
    args = parser.parse_args()
    
    try:
        # CRITICAL: Set MCP mode BEFORE any logging to ensure clean stdout
        os.environ['MCP_MODE'] = '1'

        # Ensure no color output or ANSI escape sequences in MCP mode
        os.environ['NO_COLOR'] = '1'
        os.environ['TERM'] = 'dumb'
        os.environ['FORCE_COLOR'] = '0'
        os.environ['COLORTERM'] = ''
        os.environ['ANSI_COLORS_DISABLED'] = '1'
        os.environ['PYTHONUNBUFFERED'] = '1'
        os.environ['PYTHONIOENCODING'] = 'utf-8'

        # Disable Python buffering to ensure clean MCP JSON communication

        # Clean up stale processes and acquire lock
        cleanup_stale_processes()

        lock_fd = acquire_lock()
        if lock_fd is None:
            # Use file logging only - no stderr output in MCP mode
            logger.error("Failed to acquire lock. Another instance may be running.")
            sys.exit(1)
            
        # Set up signal handlers
        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)
            
        # Initialize Futu connection with file logging only
        logger.info("Initializing Futu connection for MCP server...")
        if init_futu_connection(args.host, args.port):
            logger.info("Successfully initialized Futu connection")
            logger.info("Starting MCP server in stdio mode - stdout reserved for JSON communication")

            try:
                # Run MCP server - stdout will be used for JSON communication only
                logger.info("About to call mcp.run() without transport parameter")
                mcp.run()
                logger.info("mcp.run() completed successfully")
            except KeyboardInterrupt:
                logger.info("Received keyboard interrupt, shutting down gracefully...")
                cleanup_all()
                os._exit(0)
            except Exception as e:
                logger.error(f"Error running MCP server: {str(e)}")
                cleanup_all()
                os._exit(1)
        else:
            logger.error("Failed to initialize Futu connection. MCP server will not start.")
            os._exit(1)

    except Exception as e:
        # In MCP mode, we should avoid printing to stdout
        # Log to file only
        logger.error(f"Error starting MCP server: {str(e)}")
        sys.exit(1)
    finally:
        cleanup_all() 

if __name__ == "__main__":
    main()
