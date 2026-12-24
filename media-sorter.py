import os, os.path, time, sys, datetime, csv, time, uuid, pprint, json, shutil, subprocess, errno
from functools import lru_cache
from os import close, error, stat
from PIL import Image
from PIL.ExifTags import TAGS
from hachoir.parser import createParser
from hachoir.metadata import extractMetadata
from pathlib import Path
import logging, traceback, io
import timeit
import exifread
from threading import Timer
from time import sleep
from periodic import periodic_task


## python .\media-sorter.py "SOURCE_FOLDER"
# import pyheif

# test source and target directories
sourceDir = "source"
targetBaseDir = "target"
duplicatesBaseDir = os.path.join(targetBaseDir, "duplicates")
defaultTargetDir = "sorted-media"

# default date format
dateFormat = '%Y-%m-%d'
dateTimeFormat = "%Y-%m-%d-%H-%M-%S"
dateYearMonthFormat = "%Y-%m-%d"
configYMDFormat = '%Y/%m/%d'
configMDFormat = '%m/%d'
#date time tag in exif
DATE_TIME_ORIGINAL_TAG = 36867
DATE_TIME_DIGITIZED_TAG = 36868
UTC_OFFSET_TIMEDELTA = datetime.datetime.utcnow() - datetime.datetime.now()

# we will overwrite the target files by default
overwriteFiles = True

# duplicates tag. we will append this text along with an UUID to rename a duplicate file
duplicate_tag = "_DUPLICATE_"

#supported image formats
imgFormats = ['png', 'jpg', 'jpeg']
heicDateTimeKey = 'EXIF DateTimeOriginal'
#supported video formats
videoFormats = ['m4v', 'mov', 'mp4']

#Log configurations
loggerName = "media-sorter-log"
baseLogFileName = loggerName + ".csv"
logFileHeader = ['Timestamp', 'Level', 'Message']
logger = ""

#configuration filename
configFileName = "media-sorter-config.csv"
mediaBatchSize = 512
#configuration file with full path
configFile = ""

#global variables
recurringDays = []
specialDays = []
dateRanges = []
statsDict = {}
fileIssues = {}
targetDirectoryCache = set()



def formatMessage(status, source, sourceFile, targetFile="", additonalInfo="", exceptionMsg=""):
    return status + "," + source + "," + sourceFile + "," + targetFile + "," + additonalInfo + "," + exceptionMsg


class CsvLogFormatter(logging.Formatter):
    """Write each log record as a valid CSV row, including exceptions."""
    def format(self, record):
        message = record.getMessage()
        if record.exc_info:
            message += "\n" + self.formatException(record.exc_info)
        row = io.StringIO()
        csv.writer(row).writerow([
            self.formatTime(record, self.datefmt), record.levelname, message
        ])
        return row.getvalue().rstrip("\r\n")


def logFailure(operation, filePath, reason, target="", err=None):
    """Log a failure with unambiguous file/target fields and exception details."""
    message = "operation={0}; file={1!r}; target={2!r}; reason={3}".format(
        operation, os.fspath(filePath) if filePath else "", target, reason
    )
    if err is not None:
        message += "; exception={0}: {1}".format(type(err).__name__, err)
        logger.error(message, exc_info=(type(err), err, err.__traceback__))
    else:
        logger.error(message)


def recordFileIssue(operation, filePath, reason, target="", err=None):
    """Keep concise per-file issues in memory for the final leftovers report."""
    key = os.path.normcase(os.path.abspath(os.fspath(filePath)))
    detail = "{0}: {1}".format(operation, reason)
    if target:
        detail += "; target={0!r}".format(target)
    if err is not None:
        detail += "; {0}: {1}".format(type(err).__name__, err)
    issues = fileIssues.setdefault(key, [])
    if detail not in issues:
        issues.append(detail)


def clearFileIssues(filePath):
    key = os.path.normcase(os.path.abspath(os.fspath(filePath)))
    fileIssues.pop(key, None)


@lru_cache(maxsize=1)
def findExifTool():
    """Resolve ExifTool once instead of searching PATH for every video."""
    exifTool = shutil.which("exiftool") or shutil.which("exiftool.exe")
    if not exifTool:
        localAppData = os.environ.get("LOCALAPPDATA", "")
        if localAppData:
            candidate = os.path.join(localAppData, "Programs", "ExifTool", "ExifTool.exe")
            if os.path.isfile(candidate):
                exifTool = candidate
    return exifTool


def parseExifToolDate(tags):
    """Select and parse the preferred QuickTime creation date from one JSON record."""
    preferredTags = (
        "Keys:CreationDate", "QuickTime:CreateDate", "QuickTime:MediaCreateDate",
        "QuickTime:TrackCreateDate", "QuickTime:ContentCreateDate",
        "QuickTime:DateTimeOriginal",
    )
    values = []
    for preferredTag in preferredTags:
        for tag, value in tags.items():
            if tag.lower() == preferredTag.lower() and value:
                values.append(value)
    for tag, value in tags.items():
        if tag.split(":")[-1].lower() in (
            "createdate", "mediacreatedate", "trackcreatedate",
            "contentcreatedate", "datetimeoriginal"
        ) and value and value not in values:
            values.append(value)

    for value in values:
        value = str(value).strip()
        if value.startswith("UTC "):
            value = value[4:]
        try:
            parsedDate = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            parsedDate = None
            for dateFormat in ("%Y:%m:%d %H:%M:%S", "%Y:%m:%d %H:%M:%S%z"):
                try:
                    parsedDate = datetime.datetime.strptime(value, dateFormat)
                    break
                except ValueError:
                    pass
        if parsedDate:
            if parsedDate.tzinfo is not None:
                parsedDate = parsedDate.astimezone().replace(tzinfo=None)
            if parsedDate != datetime.datetime(1904, 1, 1):
                return parsedDate
    return ""


def chunkVideoPaths(filePaths, maxFiles=100, maxArgumentChars=18000):
    """Keep multi-file ExifTool commands below Windows command-line limits."""
    batch = []
    argumentChars = 0
    for filePath in filePaths:
        filePath = os.fspath(filePath)
        nextChars = len(filePath) + 3
        if batch and (len(batch) >= maxFiles or argumentChars + nextChars > maxArgumentChars):
            yield batch
            batch = []
            argumentChars = 0
        batch.append(filePath)
        argumentChars += nextChars
    if batch:
        yield batch


def getExifToolVideoDates(filePaths):
    """Read video dates in batches, returning results keyed by normalized path."""
    filePaths = list(filePaths)
    if not filePaths:
        return {}

    if "totalVideoFiles" in statsDict:
        statsDict["totalVideoFiles"] += len(filePaths)
    exifTool = findExifTool()
    if not exifTool:
        err = FileNotFoundError("ExifTool was not found on PATH")
        return {
            os.path.normcase(os.path.abspath(path)):
                ("", "ExifTool was not found on PATH", err)
            for path in filePaths
        }

    results = {}
    for batch in chunkVideoPaths(filePaths):
        started = time.perf_counter()
        try:
            result = subprocess.run(
                [exifTool, "-json", "-G1", "-s", "-api", "QuickTimeUTC=1",
                 "-time:all"] + batch,
                capture_output=True, text=True, timeout=120
            )
            records = json.loads(result.stdout or "[]")
            if not isinstance(records, list):
                raise ValueError("ExifTool returned an unexpected JSON structure")
            batchError = None
            if result.returncode != 0:
                batchError = RuntimeError(result.stderr.strip() or "ExifTool batch returned an error")

            for record in records:
                sourceFile = record.get("SourceFile")
                if not sourceFile:
                    continue
                key = os.path.normcase(os.path.abspath(sourceFile))
                dateTaken = parseExifToolDate(record)
                if dateTaken:
                    results[key] = (dateTaken, "", None)
                else:
                    results[key] = (
                        "", "ExifTool found no usable QuickTime creation date", batchError
                    )

            for filePath in batch:
                key = os.path.normcase(os.path.abspath(filePath))
                if key not in results:
                    results[key] = (
                        "", "ExifTool returned no metadata record for this file", batchError
                    )
        except Exception as err:
            for filePath in batch:
                key = os.path.normcase(os.path.abspath(filePath))
                results[key] = ("", "ExifTool batch metadata request failed", err)
        finally:
            if "exifToolBatchCount" in statsDict:
                statsDict["exifToolBatchCount"] += 1
                statsDict["exifToolSeconds"] += time.perf_counter() - started

    return results

def setupLogging():
    logFileName = datetime.datetime.now().strftime(dateTimeFormat) + "-" + baseLogFileName
    logFile = os.path.join(targetBaseDir, logFileName)    
    print("Logfile -", logFile)

    # create logger
    logger = logging.getLogger(loggerName)
    logger.setLevel(logging.DEBUG) # log all escalated at and above DEBUG

     # create a formatter and set the formatter for the handler.
    formatter = CsvLogFormatter()

    # Add a header so the log can be opened as a useful CSV report.
    with open(logFile, 'w', newline='', encoding='utf-8') as headerFile:
        csv.writer(headerFile).writerow(logFileHeader)

    # add a file handler
    fh = logging.FileHandler(logFile, encoding='utf-8')
    fh.setLevel(logging.DEBUG) # ensure all messages are logged to file
    fh.setFormatter(formatter)
    logger.addHandler(fh)

    # # create console handler with a higher log level
    # ch = logging.StreamHandler()
    # ch.setLevel(logging.ERROR)
    # ch.setFormatter(formatter)
    # logger.addHandler(ch)

    return logger, logFile



def get_field (exif,field) :
  for (k,v) in exif.items():
     if TAGS.get(k) == field:
        return v

# extracts exif info from image files (jpg, png)
def getImageExif(filePath):
    date_taken = ""
    try:
        with Image.open(filePath) as im:
            exif =  im._getexif()
            if exif is None:
                return date_taken
            tag = -1
            if DATE_TIME_ORIGINAL_TAG in exif:
                tag = DATE_TIME_ORIGINAL_TAG
            elif DATE_TIME_DIGITIZED_TAG in exif:   
                tag = DATE_TIME_DIGITIZED_TAG         
            
            if(tag != -1):
                datestr = exif[tag]            
                if '\x00' in datestr:
                    # '\x00'at the end causes the strptime to fail
                    # tried rstrip and for some reason it is not working.. 
                    datestr =''.join(datestr.split('\x00'))                
                date_taken  = datetime.datetime.strptime(datestr, "%Y:%m:%d %H:%M:%S")
            else:
                return date_taken
    except Exception as err:
        recordFileIssue("getImageExif", filePath, "unable to read EXIF", err=err)
        statsDict["totalMissingExif"] += 1
        # print(traceback.print_exc())
    return date_taken

# extracts exif info from image files (heic)
def getHeicExif(filePath):
    date_taken = ""
    try:
        with open(filePath, 'rb') as heicFile:
            tags = exifread.process_file(heicFile)
            if heicDateTimeKey in tags.keys():                
                date_taken= datetime.datetime.strptime(str(tags[heicDateTimeKey]), "%Y:%m:%d %H:%M:%S")
    except Exception as err:
        recordFileIssue("getHeicExif", filePath, "unable to read HEIC EXIF", err=err)
           
    return date_taken

# extracts exif info from movie files ('m4v', 'mov', 'mp4')
def getExifToolVideoDate(filePath):
    """Read QuickTime creation tags using ExifTool, if it is installed."""
    exifTool = findExifTool()
    if not exifTool:
        raise FileNotFoundError("ExifTool was not found on PATH")

    result = subprocess.run(
        [exifTool, "-json", "-G1", "-s", "-api", "QuickTimeUTC=1",
         "-time:all", os.fspath(filePath)],
        capture_output=True, text=True, timeout=60
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "ExifTool could not read the file")

    records = json.loads(result.stdout)
    if not records:
        return ""
    return parseExifToolDate(records[0])


def getVideoExif(filePath, exifToolResult=None):
    exifToolIssue = "ExifTool found no usable QuickTime creation date"
    exifToolException = None
    if exifToolResult is None:
        try:
            date_taken = getExifToolVideoDate(filePath)
        except Exception as err:
            date_taken = ""
            exifToolIssue = "ExifTool could not read video metadata"
            exifToolException = err
    else:
        date_taken, exifToolIssue, exifToolException = exifToolResult
    if date_taken:
        if "videoExifToolDateCount" in statsDict:
            statsDict["videoExifToolDateCount"] += 1
        return date_taken

    hachoirIssue = "Hachoir found no usable creation date"
    try:
        parser = createParser(filePath)
        if parser:
            with parser:
                metadata = extractMetadata(parser)
            date_taken = metadata.get('creation_date') if metadata else None
            if date_taken and date_taken != datetime.datetime(1904, 1, 1):
                if "videoHachoirDateCount" in statsDict:
                    statsDict["videoHachoirDateCount"] += 1
                return date_taken - UTC_OFFSET_TIMEDELTA
            if date_taken == datetime.datetime(1904, 1, 1):
                hachoirIssue = "Hachoir returned invalid creation date 1904-01-01"
            elif metadata:
                hachoirIssue = "Hachoir metadata has no creation_date"
            else:
                hachoirIssue = "Hachoir returned no metadata"
        else:
            hachoirIssue = "Hachoir could not create a parser"
    except Exception as err:
        hachoirIssue = "Hachoir failed to parse video"
        hachoirException = err
    else:
        hachoirException = None

    statsDict["totalMissingExif"] += 1
    if "videoNoDateCount" in statsDict:
        statsDict["videoNoDateCount"] += 1
    recordFileIssue(
        "getVideoExif", filePath,
        exifToolIssue + "; " + hachoirIssue,
        err=exifToolException or hachoirException
    )
    return ""


# extracts dates from the media files. We retrive creation date, modification and date taken
def get_dates(filePath, fileName, videoExifResult=None):
    dates = {}
    # logger = logging.getLogger(loggerName)
    # print(filePath)
    #dates["creation_date"]  = datetime.datetime.strptime(time.ctime(os.path.getctime(filePath)), "%c")
    #dates["modification_date"]  = datetime.datetime.strptime(time.ctime(os.path.getmtime(filePath)), "%c")
    #codex suggested changes to above two lines
    # Read both timestamps from one filesystem stat call.
    try:
        fileStat = os.stat(filePath)
    except OSError as err:
        dates["creation_date"] = ""
        dates["modification_date"] = ""
        recordFileIssue("get_dates.timestamps", filePath, "unable to read file timestamps", err=err)
    else:
        for dateKey, timestamp in (
            ("creation_date", fileStat.st_ctime),
            ("modification_date", fileStat.st_mtime),
        ):
            try:
                dates[dateKey] = datetime.datetime.fromtimestamp(timestamp)
            except OSError as err:
                dates[dateKey] = ""
                recordFileIssue("get_dates." + dateKey, filePath, "unable to convert file timestamp", err=err)
    dates["date_taken"] = ""
   
   # for supported image files lets extract exif information
    fileExtension = os.path.splitext(fileName)[1][1:].lower()
    if fileExtension in imgFormats:  
        dates["date_taken"] = getImageExif(filePath)  
    # check for heic file
    elif fileExtension == "heic":
        dates["date_taken"] = getHeicExif(filePath)
    # for supported video files lets extract metatdata
    elif fileExtension in videoFormats:
        dates["date_taken"] = getVideoExif(filePath, videoExifResult)
    #everything else just defaults to creation date
    else:
        statsDict["totalMissingExif"] += 1
    
    if dates["date_taken"] == datetime.datetime(1904, 1, 1):
        #invalid exif information. ignore it
        recordFileIssue("get_dates", filePath, "invalid EXIF date 1904-01-01")
        dates["date_taken"] = ""
       
    return dates

def checkAndMoveFile(filePath, target):
    try:
        Path(filePath).rename(target)
        statsDict["totalMoveSuccess"] += 1
        clearFileIssues(filePath)
    except FileExistsError as fileExists:
        return False, "FileExistsError"
    except Exception as err:
        recordFileIssue("checkAndMoveFile", filePath, "unable to move file", target=target, err=err)
        return False, "EXCEPTION"
    return True, "SUCCESS"

def createDuplicateFileName(fileName):
    path = Path(fileName)    
    fileStem = path.stem
    # if filename already contains duplicate tag, remove it add a new UUID
    if duplicate_tag in path.stem:
        fileStem = fileStem.partition(duplicate_tag)[0]
        print("duplicate file stem = ", fileStem)

    return str(path.with_name(f"{fileStem}{duplicate_tag}{uuid.uuid1()}{path.suffix}"))

#moves files after creating target dreictory. It will prepend the target directory with any
# string provided in preString parameter 
def moveFile(filePath, file, dirName, mediaDateTime, addMediaDateTimeToFolderName, additionalFolderPrefix=""):

    dirName = dirName.strip()
    if(addMediaDateTimeToFolderName):
       datePrefix = mediaDateTime.strftime(dateFormat)
       dirName = datePrefix + (" " + dirName if dirName else "")

    additionalFolderPrefix = additionalFolderPrefix.strip()
    if additionalFolderPrefix:
        dirName = additionalFolderPrefix + (" " + dirName if dirName else "")
    # if the file is the file which was sorted earlier by us as duplicate, then move it to 
    # duplicates folder again
    monthName = mediaDateTime.strftime("%m") + "-" + mediaDateTime.strftime("%b")
    if duplicate_tag in file:
        # statsDict["totalDuplicates"] += 1
        targetDir = os.path.join(duplicatesBaseDir, mediaDateTime.strftime("%Y"), monthName, dirName)
    else:
        targetDir = os.path.join(targetBaseDir, mediaDateTime.strftime("%Y"), monthName, dirName)        
    # Avoid repeating the same directory existence checks for every file.
    ensureTargetDirectory(targetDir)
    #finally create target file name
    target = os.path.join(targetDir,file) 

    moveSuccess, errorCode = checkAndMoveFile(filePath, target)
    
    if not moveSuccess:
        #failed to move file. is it due to file already exising?
        if errorCode == "FileExistsError" :
            statsDict["totalDuplicates"] += 1
            #file already exists. Try moving it to duplicates folder
            targetDir = os.path.join(duplicatesBaseDir, mediaDateTime.strftime("%Y"), monthName, dirName)
            ensureTargetDirectory(targetDir)
            target = os.path.join(targetDir, file)  
            moveSuccess, errorCode = checkAndMoveFile(filePath, target)
            if not moveSuccess:
                # failed to move file. File exists in duplicate folder too
                # is it due to file already exising even under duplicates folder
                if errorCode == "FileExistsError" :
                    # yeah. the file exists there too. lets jus add date time stamp to file name and try again
                    target = createDuplicateFileName(target)
                    moveSuccess, errorCode = checkAndMoveFile(filePath, target)
                    if not moveSuccess and errorCode == "FileExistsError":
                        recordFileIssue(
                            "moveFile", filePath,
                            "duplicate file name still exists after UUID retry",
                            target=target
                        )

    return moveSuccess


def ensureTargetDirectory(targetDir):
    key = os.path.normcase(os.path.abspath(os.fspath(targetDir)))
    if key not in targetDirectoryCache:
        Path(targetDir).mkdir(parents=True, exist_ok=True)
        targetDirectoryCache.add(key)

# generic date comparer method. It will compare dates in MM/DD format by default
# if includeYearsInComparison set to True it will use the date format YYYY/MM/DD 
def dateComparer(dateFromList, dateToCheck, isSpecialDay=False):

    #for recurring day comparision we consider only month and day
    format = "%m/%d"

    if isSpecialDay:
        #for special day comparision we consider year, month and day
        format = dateFormat
    return (dateFromList['day'].strftime(format) == dateToCheck.strftime(format))



def checkDay(dateList, dateToCheck, isSpecialDay=False):
    if(dateToCheck == ""):
        return []
    return list(filter(lambda d:dateComparer(d, dateToCheck, isSpecialDay) , dateList))



# sort a file either based on recurring days or special day. by default it will sort based on recurring day
# 
def sortRecurringAndSpecialDayFiles(root, file, filePath, dates, isSpecialDay):
    #finds point of interest date and then moved based on date_taken, modification date and creation date in that order
     #check for exif data
    dateList = recurringDays
    if(isSpecialDay):
        dateList = specialDays
    if dates["date_taken"] != "" :
        # we have exif data. We will only use this for our range comparision.
        # if exif date taken is present and does not fall in range, we don't use
        # creation and modification dates for range check. If date_taken is not present
        # then the media will be sorted based on date
        # check if exif date taken falls in our range
        poiDay = checkDay(dateList, dates["date_taken"], isSpecialDay)
        if(len(poiDay) > 0):
            return moveFile(filePath, file, poiDay[0]['dirName'], dates["date_taken"], True)
    else :
        # no exif date taken data. Lets try creation date and modification date
        # check for creation date
        poiDay = checkDay(dateList, dates["creation_date"], isSpecialDay)
        if(len(poiDay) > 0):        
            return moveFile(filePath, file, poiDay[0]['dirName'], dates["creation_date"], True)
    
        #finally check for modification date
        poiDay = checkDay(dateList, dates["modification_date"], isSpecialDay)
        if(len(poiDay) > 0):
            return moveFile(filePath, file, poiDay[0]['dirName'], dates["modification_date"], True)
    
    return None



#simple wrapper function for sortRecurringAndSpecialDayFiles. Call
# sortRecurringAndSpecialDayFiles with specialDay parameter set to False
def moveByRecurringDay(root, file, filePath, dates):    
    return sortRecurringAndSpecialDayFiles (root, file, filePath, dates, False)



#simple wrapper function for sortRecurringAndSpecialDayFiles. Call
# sortRecurringAndSpecialDayFiles with specialDay parameter set to True
def moveBySpecialDay(root, file, filePath, dates):
    return sortRecurringAndSpecialDayFiles (root, file, filePath, dates, True)
 

def isInRangeChecker(dateRange, dateToCheck):
    return (dateRange["rangeStart"] <= dateToCheck <= dateRange["rangeEnd"])

def isInRange(dateRanges, dateToCheck):
    if(dateToCheck == ""):
        return []
    return list(filter(lambda dateRange:isInRangeChecker(dateRange, dateToCheck) , dateRanges))


def sortOnRange(root, file, filePath, dates):

    if dates["date_taken"] != "" :
        # we have exif data. We will only use this for our range comparision.
        # if exif date taken is present and does not fall in range, we don't use
        # creation and modification dates for range check. If date_taken is not present
        # then the media will be sorted based on date
        # check if exif date taken falls in our range
        dateRange = isInRange(dateRanges, dates["date_taken"])
        if(len(dateRange) == 0):
            #exif date taken does not fall in range. Return false
            return None
    else:
        # no exif date taken data. Lets try creation date and modification date
        dateRange = isInRange(dateRanges, dates["creation_date"])
        if(len(dateRange) == 0):
            #finally lets try if modification date atleast falls in the given range
            dateRange = isInRange(dateRanges, dates["modification_date"])
            if(len(dateRange) == 0):
                #none of the three dates are in our range, return False
                # msg = str(dates["date_taken"])
                # msg = msg + " and " + str(dates["creation_date"]) 
                # msg = msg + " and " + str(dates["modification_date"])
                # msg = msg + " not in range"
                # logger.info(formatMessage("INFO", "sortOnRange", filePath, "", msg))
                return None

    # one of either exif date taken, creation date or modification date is within given range        
    preFix = dateRange[0]["rangeStart"].strftime(dateFormat) + " to " + dateRange[0]["rangeEnd"].strftime(dateFormat)
    # logger.info(formatMessage("INFO", "sortOnRange", filePath,"", "sorting by range"))
    return moveFile(filePath, file, dateRange[0]['dirName'], dateRange[0]["rangeStart"], False, preFix)



 # this method will sort the media by date. order of precedence is date taken, creation date and then
 # modificaiton date    
def sortByDate(root, file, filePath, dates):

    # files does not fall under on recurring day, special day or range
    # we just move the file to a folder named with format YYYY-MM 
    # named after either date taken or created 
    if(dates["date_taken"] != ""):        
        moveSuccess = moveFile(filePath, file, dates["date_taken"].strftime(dateYearMonthFormat), dates["date_taken"], False )
        if moveSuccess:
            statsDict["totalProcessedOnExifDate"] += 1
        return moveSuccess
    elif(dates["creation_date"] != ""): 
        moveSuccess = moveFile(filePath, file, dates["creation_date"].strftime(dateYearMonthFormat), dates["creation_date"], False)
        if moveSuccess:
            statsDict["totalProcessedOnCreationDate"] += 1
        return moveSuccess
    elif(dates["modification_date"] != ""): 
        moveSuccess = moveFile(filePath, file, dates["modification_date"].strftime(dateYearMonthFormat), dates["modification_date"], False)
        if moveSuccess:
            statsDict["totalProcessedOnModifiedDate"] += 1
        return moveSuccess
    else:
        recordFileIssue("sortByDate", filePath, "no usable EXIF, creation, or modification date")
        return False    


def removeEmptyDirs(sourceDir):
    removed = 0
    errors = 0
    sourcePath = os.path.normcase(os.path.abspath(os.fspath(sourceDir)))
    for root, subdirs, files in os.walk(sourceDir, topdown=False):
        rootPath = os.path.normcase(os.path.abspath(root))
        if rootPath == sourcePath or isPathWithin(root, targetBaseDir):
            continue
        try:
            os.rmdir(root)
            removed += 1
        except OSError as err:
            # Nonempty directories are expected when files remain in the source.
            if err.errno not in (errno.ENOTEMPTY, errno.EEXIST) and getattr(err, "winerror", None) not in (145, 183):
                errors += 1
    return removed, errors



# Process a bounded group at a time so video dates can be read in ExifTool batches.
def processMediaBatch(mediaFiles, useConfigFile):
    videoPaths = [
        filePath for root, file, filePath in mediaFiles
        if os.path.splitext(file)[1][1:].lower() in videoFormats
    ]
    videoExifResults = getExifToolVideoDates(videoPaths)

    for root, file, filePath in mediaFiles:
        statsDict["totalFilesProcessed"] += 1
        fileExtension = os.path.splitext(file)[1][1:].lower()
        extensionLabel = fileExtension or "[no extension]"
        statsDict["fileTypeCounts"][extensionLabel] = (
            statsDict["fileTypeCounts"].get(extensionLabel, 0) + 1
        )
        videoExifResult = None
        if fileExtension in videoFormats:
            key = os.path.normcase(os.path.abspath(filePath))
            videoExifResult = videoExifResults.get(key)
        try:
            metadataStarted = time.perf_counter()
            try:
                dates = get_dates(filePath, file, videoExifResult)
            finally:
                statsDict["dateMetadataSeconds"] += time.perf_counter() - metadataStarted

            sortStarted = time.perf_counter()
            try:
                if useConfigFile:
                    result = moveBySpecialDay(root, file, filePath, dates)
                    if result is not None:
                        if result:
                            statsDict["totalSortedOnSpecialDate"] += 1
                        continue
                    result = moveByRecurringDay(root, file, filePath, dates)
                    if result is not None:
                        if result:
                            statsDict["totalSortedOnRecurringDate"] += 1
                        continue
                    result = sortOnRange(root, file, filePath, dates)
                    if result is not None:
                        if result:
                            statsDict["totalSortedOnRange"] += 1
                        continue
                if sortByDate(root, file, filePath, dates):
                    statsDict["totalSortedOnDate"] += 1
            finally:
                statsDict["sortMoveSeconds"] += time.perf_counter() - sortStarted
        except Exception as err:
            recordFileIssue("processMedia", filePath, "unexpected error while processing file", err=err)


# Runs through the source in bounded batches to cap memory use.
def processMedia(configFile, useConfigFile):
    mediaFiles = []
    for root, subdirs, files in os.walk(sourceDir):
        statsDict["totalDirProcessed"] += len(subdirs)
        # Do not revisit output files when the target is nested under the source.
        subdirs[:] = [directory for directory in subdirs
                      if not isPathWithin(os.path.join(root, directory), targetBaseDir)]
        for file in files:
            filePath = os.path.join(root, file)
            if filePath == configFile:
                continue
            mediaFiles.append((root, file, filePath))
            if len(mediaFiles) >= mediaBatchSize:
                processMediaBatch(mediaFiles, useConfigFile)
                mediaFiles.clear()
    if mediaFiles:
        processMediaBatch(mediaFiles, useConfigFile)


def isPathWithin(path, parent):
    """Return True when path is parent or one of its descendants."""
    try:
        path = os.path.normcase(os.path.abspath(os.fspath(path)))
        parent = os.path.normcase(os.path.abspath(os.fspath(parent)))
        return os.path.commonpath([path, parent]) == parent
    except (OSError, ValueError):
        return False


def collectLeftoverFiles(sourceDir, configFile):
    leftovers = []
    for root, subdirs, files in os.walk(sourceDir):
        subdirs[:] = [directory for directory in subdirs
                      if not isPathWithin(os.path.join(root, directory), targetBaseDir)]
        for file in files:
            filePath = os.path.join(root, file)
            if filePath == configFile:
                continue
            key = os.path.normcase(os.path.abspath(filePath))
            reasons = fileIssues.get(key, [])
            if not reasons:
                reasons = ["No failure was recorded; file may have been skipped or changed during processing"]
            leftovers.append((filePath, reasons))
    return leftovers


def printLeftoverSummary(leftovers):
    lines = [
        "Files successfully moved: {0}".format(statsDict["totalMoveSuccess"]),
        "Files failed to move / left in source: {0}".format(len(leftovers)),
    ]
    if leftovers:
        for filePath, reasons in leftovers:
            lines.append("FILE: {0}".format(filePath))
            lines.extend("  REASON: {0}".format(reason) for reason in reasons)
    else:
        lines.append("No files were left behind.")

    summary = "\n".join(lines)
    print("\n" + summary + "\n")
    logger.info(summary)


def parseConfigDate(value):
    """Parse dated config fields in year-first or US month-first slash format."""
    value = (value or "").strip()
    for dateFormat in (configYMDFormat, "%m/%d/%Y"):
        try:
            return datetime.datetime.strptime(value, dateFormat)
        except ValueError:
            pass
    raise ValueError(
        "Invalid configuration date {0!r}; expected YYYY/MM/DD or MM/DD/YYYY".format(value)
    )


def parseRecurringDate(value):
    """Parse recurring dates with or without a year; recurring matching uses month/day."""
    try:
        return parseConfigDate(value)
    except ValueError:
        value = (value or "").strip()
        try:
            # Use a leap year so February 29 remains a valid recurring date.
            return datetime.datetime.strptime("2000/" + value, "%Y/" + configMDFormat)
        except ValueError:
            raise ValueError(
                "Invalid recurring date {0!r}; expected MM/DD, YYYY/MM/DD, or MM/DD/YYYY".format(value)
            )

# reads configuration file and sets up internal data structures
def readConfiguration():
    
    configFile = os.path.join(os.path.dirname(os.path.realpath(__file__)), configFileName)
    if not os.path.isfile(configFile):
        logger.info(formatMessage("INFORMATION", "readConfiguration", configFile, "", "Configuration file does not exist in default location. Trying under source directory "))
        configFile = os.path.join(sourceDir, configFileName)
        if not os.path.isfile(configFile):
            configFile = ""
            msg = "Config  - NOT FOUND. Files will be sorted based only on dates. order of precedence is exif_date > creation_date > modification_date"
            logger.info(formatMessage("INFORMATION", "readConfiguration", configFile, "", msg))
            print(msg)
            
            return configFile, False
    
    logger.info(formatMessage("SUCCESS", "readConfiguration", configFile, "", "Found Configuration file"))

    print("Config  -", configFile, "\n")
    with open(configFile, 'r') as data:      
        for line in csv.DictReader(data):
            print(line)
            if "type" in line:
                if line['type'] == 'recurringDay':
                    recurringDay = {}
                    # The year is accepted for convenience but ignored by recurring matching.
                    day = parseRecurringDate(line['from'])
                    recurringDay['day'] = day
                    recurringDay['dirName'] = line['dirName']
                    recurringDays.append(recurringDay)
                elif line['type'] == 'specialDay':
                    specialDay = {}
                    day = parseConfigDate(line['from'])
                    specialDay['day'] = day
                    specialDay['dirName'] = line['dirName']
                    specialDays.append(specialDay)
                elif line['type'] == 'range':
                    dataRange = {}
                    rangeStart = parseConfigDate(line['from'])
                    dataRange['rangeStart'] = rangeStart
                    # To has to be until the end of the specified day. 
                    temp = parseConfigDate(line['to'])
                    rangeEnd = datetime.datetime(temp.year, temp.month, temp.day, 23, 59, 59)
             
                    dataRange['rangeEnd'] = rangeEnd
                    dataRange['dirName'] = line['dirName']
                    dateRanges.append(dataRange)
    
    return configFile, True
    
    # print("\nRecurring Days ------ ")
    # print(recurringDays)
    # print("\nSpecial Days ------ ")
    # print(specialDays)
    # print("\nRanges Days ------ ")
    # print(dateRanges)
    # print("\n")
    
def printHelp():
    print("This scripts sorts your media based on the data provided in the configuration file 'days.csv'\n")
    print("days.csv format is simple. It is a csv file with four columns 'type', 'from', 'to', 'dirName'\n")
    print("type indicate what kind of entry particular line is. Allowe values or 'recurringDay', 'specialDay' and 'range'")
    print("\ntype 'recurringDay' requires only from column with date format MM/DD, YYYY/MM/DD, or MM/DD/YYYY. Any supplied year is ignored; the day recurs each year. All files with any one of date taken, creation or modification date are moved to its own directory with name provided in 'dirName' column prepended by its year")
    print("\ntype 'specialDay' requires only from column with date format YYYY/MM/DD or MM/DD/YYYY. All files with any one of date taken, creation or modification date are moved to its own directory with name provided in 'dirName' column")
    print("\ntype 'range' requires from and to column with date format YYYY/MM/DD or MM/DD/YYYY. All files with any one of date taken, creation or modification date (exif_date > creation_date > modification_date) falling within the given range are moved to its own directory with name provided in 'dirName' column\n")
    print("     usage:")
    print("     media-sorter <source-directory> <target-directory>")
    print("     <source-directory> defaults to current directory")
    print("     <target-directory> defaults to 'sorted-media' and a new directory will be created. IF THE TARGET DIRECTORY EXISTS ALL EXISTING FILES WILL BE OVERWRITTEN\n")


def readCmdLine():
    n = len(sys.argv)
    if(n == 2):
        sourceDir = Path(sys.argv[1]).absolute()
        dateTimePrefix = datetime.datetime.now().strftime(dateTimeFormat) + "-"
        targetBaseDir = Path(os.path.join(Path(sourceDir).parent.absolute(), dateTimePrefix + defaultTargetDir)).absolute()
    elif(n == 3):
        sourceDir = Path(sys.argv[1]).absolute()
        targetBaseDir = Path(sys.argv[2]).absolute()
    else:
        printHelp()
        
    # create target directory
    Path(targetBaseDir).mkdir(parents=True, exist_ok=True)
    # base folder for duplicates
    duplicatesBaseDir = os.path.join(targetBaseDir, "duplicates")
    
    return sourceDir, targetBaseDir, duplicatesBaseDir

def init():
    statsDict = {
    "startTime" : timeit.default_timer(),
    "endTime" : 0,
    "totalFilesProcessed": 0,
    "totalDirProcessed":0,
    "totalVideoFiles": 0,
    "exifToolBatchCount": 0,
    "exifToolSeconds": 0.0,
    "videoExifToolDateCount": 0,
    "videoHachoirDateCount": 0,
    "videoNoDateCount": 0,
    "dateMetadataSeconds": 0.0,
    "sortMoveSeconds": 0.0,
    "fileTypeCounts": {},
    "leftoverScanSeconds": 0.0,
    "cleanupSeconds": 0.0,
    "emptyDirsRemoved": 0,
    "cleanupDirectoryErrors": 0,
    "totalFailures" : 0,
    "totalMoveSuccess" : 0,
    "totalMoveFailed" : 0,
    "totalMissingExif" : 0,
    "totalDuplicates" : 0,
    "totalProcessedOnExifDate" : 0,
    "totalProcessedOnModifiedDate" : 0,
    "totalProcessedOnCreationDate" : 0,
    "totalSortedOnSpecialDate" : 0,
    "totalSortedOnRecurringDate" : 0,
    "totalSortedOnDate" : 0,
    "totalSortedOnRange" : 0
    }
    return statsDict

# calculates and returns a formatted execution time
# if endTime is given then it will use that. Otherwise it will retreive the end time from statistics dictionary
# endtime is timeit.default_timer()
def getExecutionTime(endTime=""):
    if endTime == "":
        endTime = statsDict["endTime"] 
    executionTime = endTime - statsDict["startTime"]

    # output running time in a nice format.
    mins, secs = divmod(executionTime, 60)
    hours, mins = divmod(mins, 60)

    return ("%d:%d:%d" % (hours, mins, secs))

def printStatistics():
    statsDict["endTime"] = timeit.default_timer()
    elapsedSeconds = max(statsDict["endTime"] - statsDict["startTime"], 0.001)

    # print("\nHere are the statsDict ... \n",statsDict, "\n")
    print()
    msg = "total directories processed - {0}".format(statsDict["totalDirProcessed"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "total files processed - {0}".format(statsDict["totalFilesProcessed"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    extensions = ", ".join(
        "{0}: {1}".format(extension, count)
        for extension, count in sorted(statsDict["fileTypeCounts"].items())
    ) or "none"
    msg = "files by extension - {0}".format(extensions)
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "average processing rate (files/second) - {0:.2f}".format(
        statsDict["totalFilesProcessed"] / elapsedSeconds
    )
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "video files processed - {0}; ExifTool batches - {1}".format(
        statsDict["totalVideoFiles"], statsDict["exifToolBatchCount"]
    )
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "ExifTool batch time (seconds) - {0:.2f}".format(statsDict["exifToolSeconds"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "video dates: ExifTool {0}; Hachoir fallback {1}; unavailable {2}".format(
        statsDict["videoExifToolDateCount"], statsDict["videoHachoirDateCount"],
        statsDict["videoNoDateCount"]
    )
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "per-file stat and metadata time (seconds) - {0:.2f}".format(statsDict["dateMetadataSeconds"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "sorting and move time (seconds) - {0:.2f}".format(statsDict["sortMoveSeconds"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "leftover scan time (seconds) - {0:.2f}".format(statsDict["leftoverScanSeconds"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "empty source directories removed - {0}; cleanup errors - {1}; cleanup time (seconds) - {2:.2f}".format(
        statsDict["emptyDirsRemoved"], statsDict["cleanupDirectoryErrors"], statsDict["cleanupSeconds"]
    )
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "successfully moved - {0}".format(statsDict["totalMoveSuccess"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "failed to move / left in source - {0}".format(statsDict["totalMoveFailed"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "count of duplicates - {0}".format(statsDict["totalDuplicates"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "count of media files sorted based on special date - {0}".format(statsDict["totalSortedOnSpecialDate"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "count of media files sorted based on range - {0}".format(statsDict["totalSortedOnRange"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "count of media files sorted based on recurring date - {0}".format(statsDict["totalSortedOnRecurringDate"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "count of media files sorted based on date - {0} [based on exif date ({1}) + creation date ({2}) + modification date ({3})]".format(statsDict["totalSortedOnDate"], statsDict["totalProcessedOnExifDate"], statsDict["totalProcessedOnCreationDate"], statsDict["totalProcessedOnModifiedDate"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "count of media files having VALID Exif data - {0}".format(statsDict["totalProcessedOnExifDate"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "count of media files having INVALID Exif data  - {0}".format(statsDict["totalMissingExif"])
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))

    msg = "total exeuction time (HH:MM:SS) - {0} ".format(getExecutionTime())
    print(msg)
    logger.info(formatMessage("SUCCESS", "printStatistics", msg, "", ""))  

    print()

    return

@periodic_task(1)
def printProgressStatus():
    msg = "\rDirectories scanned = {0}, files procssed = {1}, time = (HH:MM:SS) {2}  ".format(statsDict["totalDirProcessed"], statsDict["totalFilesProcessed"], getExecutionTime(timeit.default_timer()))
    print(msg, end="")


if __name__ == "__main__":    
    profile = False

    sourceDir, targetBaseDir, duplicatesBaseDir = readCmdLine()
    print()
    print("Source - ", sourceDir)
    print("Target - ", targetBaseDir)
    print("duplicates (if any) - ", duplicatesBaseDir)

    # setup statistics gathering
    statsDict = init()

    # setup logging
    logger, logFile = setupLogging()  
    logger.info(formatMessage("SUCCESS", "__main__", str(sourceDir), "", "Source directory set"))
    logger.info(formatMessage("SUCCESS", "__main__", str(targetBaseDir), "", "Target directory set"))
    logger.info(formatMessage("SUCCESS", "__main__", str(duplicatesBaseDir), "", "Target duplicates directory set"))

    # read configuration
    configFile, useConfigFile = readConfiguration()
    
    # process all media files
    progressStop = printProgressStatus()
    try:
        if profile:
            import cProfile, pstats
            profiler = cProfile.Profile()
            profiler.enable()
            processMedia(configFile, useConfigFile)
            profiler.disable()
            stats = pstats.Stats(profiler).sort_stats('tottime')
            # stats.strip_dirs()
            stats.dump_stats('profile_data')
            stats.print_stats()
        else:
            processMedia(configFile, useConfigFile)
    finally:
        progressStop.set()
        print()

    # Count and report actual files still in the source, rather than move attempts.
    leftoverScanStarted = time.perf_counter()
    leftoverFiles = collectLeftoverFiles(sourceDir, configFile)
    statsDict["leftoverScanSeconds"] = time.perf_counter() - leftoverScanStarted
    statsDict["totalFailures"] = len(leftoverFiles)
    statsDict["totalMoveFailed"] = len(leftoverFiles)

    cleanupStarted = time.perf_counter()
    statsDict["emptyDirsRemoved"], statsDict["cleanupDirectoryErrors"] = removeEmptyDirs(sourceDir)
    statsDict["cleanupSeconds"] = time.perf_counter() - cleanupStarted

    #print statistics
    printStatistics()
    # Print and log the detailed leftover list after the standard statistics.
    printLeftoverSummary(leftoverFiles)
    #copy configfile to target directory so we know what configuration was used to sort media
    configInTargetDir = os.path.join(targetBaseDir, configFileName)
    open(configInTargetDir, 'wb').write(open(configFile, 'rb').read())

    print("Find complete summary in log file - ", logFile, "\n")
   
